"""Leitura das tomadas pela rede local (protocolo LAN da Tuya, porta 6668).

Medido em 14/12/2026: pela nuvem, as tomadas só mandam potência quando ela muda bastante
ou depois de minutos (a "Server" mudava a cada 1,5–6 min). Pela rede, pedindo uma nova
medição (UPDATEDPS) antes de ler, a potência vem fresca a cada leitura.

Ordem: tenta pelo IP da rede local; se a tomada não for alcançável (rede de convidados,
outro local, desligada), o painel segue lendo pela nuvem como antes.

- A chave local vem da própria nuvem (``CustomerDevice.local_key``), nada fica gravado.
- O IP é descoberto varrendo as redes de ``TUYA_LOCAL_NETWORKS`` na porta 6668 e testando
  as chaves: só a chave certa decifra a resposta de cada tomada.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import tinytuya

log = logging.getLogger("tuya-dash")

PORT = 6668
VERSIONS = (3.3, 3.4, 3.5)
SOCKET_TIMEOUT_S = 2.0
DISCOVER_EVERY_S = 600   # nova varredura para tomadas ainda não achadas na rede
MAX_FAILS = 3            # falhas seguidas até esquecer o IP (volta a descobrir depois)
MAX_HOSTS = 1024         # não varre redes maiores que /22

# Mapa padrão de tomadas com medição, usado quando a nuvem não informa o local_strategy
DEFAULT_PLUG_DPS = {1: "switch_1", 9: "countdown_1", 17: "add_ele", 18: "cur_current",
                    19: "cur_power", 20: "cur_voltage"}
MEASURE_CODES = ("cur_current", "cur_power", "cur_voltage")


def networks_from_env(env: dict) -> list[ipaddress.IPv4Network]:
    """TUYA_LOCAL_NETWORKS=192.168.31.0/24[,…]. Vazio: a /24 do IP desta máquina. "off" desliga."""
    raw = (env.get("TUYA_LOCAL_NETWORKS") or "").strip()
    if raw.lower() in ("off", "0", "false", "no"):
        return []
    nets = []
    if raw:
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                net = ipaddress.ip_network(part, strict=False)
            except ValueError:
                log.warning("TUYA_LOCAL_NETWORKS: rede inválida %r", part)
                continue
            if net.version == 4 and net.num_addresses <= MAX_HOSTS:
                nets.append(net)
            else:
                log.warning("TUYA_LOCAL_NETWORKS: %s ignorada (só IPv4 até /22)", part)
        return nets
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # não envia nada; só escolhe a interface de saída
            ip = s.getsockname()[0]
    except OSError:
        return []
    net = ipaddress.ip_network(f"{ip}/24", strict=False)
    if net.subnet_of(ipaddress.ip_network("172.16.0.0/12")):
        log.info("leitura local: %s parece rede do Docker; defina TUYA_LOCAL_NETWORKS "
                 "com a rede das tomadas (ex.: 192.168.31.0/24)", net)
    return [net] if net.is_private else []


class _Host:
    def __init__(self, ip: str, version: float, dev: tinytuya.OutletDevice):
        self.ip = ip
        self.version = version
        self.dev = dev
        self.fails = 0
        self.last_ok = 0.0


class LocalReader:
    def __init__(self, networks: list[ipaddress.IPv4Network]):
        self.networks = networks
        self.hosts: dict[str, _Host] = {}   # device id -> onde ela responde
        self._last_discover = 0.0
        self._discovering = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tuya-local")

    @property
    def enabled(self) -> bool:
        return bool(self.networks)

    # ------------------------------------------------------------- mapa de DPs
    @staticmethod
    def dp_map(device) -> dict[str, str]:
        """dp id (texto, como vem da tomada) -> código. Só DPs sem conversão de valor."""
        strategy = getattr(device, "local_strategy", None) or {}
        out = {}
        for dp_id, info in strategy.items():
            if info.get("value_convert") in (None, "default") and info.get("status_code"):
                out[str(dp_id)] = info["status_code"]
        if not out and "cur_power" in (device.status or {}):
            out = {str(k): v for k, v in DEFAULT_PLUG_DPS.items()}
        return out

    def _candidates(self, devices) -> list:
        return [d for d in devices
                if getattr(d, "local_key", None) and "cur_power" in (d.status or {})
                and self.dp_map(d)]

    # -------------------------------------------------------------- descoberta
    def discover_soon(self, devices):
        """Procura em segundo plano as tomadas ainda sem IP (no máximo a cada DISCOVER_EVERY_S)."""
        if not self.enabled or time.time() - self._last_discover < DISCOVER_EVERY_S:
            return
        missing = [d for d in self._candidates(devices) if d.id not in self.hosts]
        if not missing or self._discovering.locked():
            return
        self._last_discover = time.time()
        threading.Thread(target=self._discover, args=(missing,), daemon=True,
                         name="tuya-local-discover").start()

    def _open_hosts(self) -> list[str]:
        def probe(ip: str):
            try:
                with socket.create_connection((ip, PORT), timeout=0.6):
                    return ip
            except OSError:
                return None
        ips = [str(h) for net in self.networks for h in net.hosts()]
        with ThreadPoolExecutor(max_workers=64) as ex:
            return [ip for ip in ex.map(probe, ips) if ip]

    def _discover(self, missing: list):
        with self._discovering:
            started = time.time()
            taken = {h.ip for h in self.hosts.values()}
            open_ips = [ip for ip in self._open_hosts() if ip not in taken]
            found = []
            for ip in open_ips:
                for d in list(missing):
                    host = self._try(d, ip)
                    if host:
                        self.hosts[d.id] = host
                        missing.remove(d)
                        found.append(f"{d.name} ({ip}, v{host.version})")
                        break
            log.info("leitura local: %d na rede, %d achadas em %.0fs%s; %d seguem pela nuvem",
                     len(open_ips), len(found), time.time() - started,
                     (": " + ", ".join(found)) if found else "", len(missing))

    @staticmethod
    def _try(device, ip: str) -> _Host | None:
        for ver in VERSIONS:
            dev = tinytuya.OutletDevice(device.id, ip, device.local_key, version=ver)
            dev.set_socketTimeout(SOCKET_TIMEOUT_S)
            dev.set_socketRetryLimit(1)
            dev.set_socketPersistent(False)
            try:
                st = dev.status()
            except Exception:  # noqa: BLE001
                continue
            if isinstance(st, dict) and isinstance(st.get("dps"), dict):
                return _Host(ip, ver, dev)
        return None

    # ----------------------------------------------------------------- leitura
    def read(self, devices) -> dict[str, dict]:
        """device id -> {código: valor bruto} das tomadas que responderam pela rede."""
        if not self.enabled:
            return {}
        by_id = {d.id: d for d in devices}
        jobs = {dev_id: self._pool.submit(self._read_one, h, by_id[dev_id])
                for dev_id, h in list(self.hosts.items()) if dev_id in by_id}
        out = {}
        for dev_id, fut in jobs.items():
            host = self.hosts.get(dev_id)
            try:
                values = fut.result(timeout=SOCKET_TIMEOUT_S * 3 + 1)
            except Exception as e:  # noqa: BLE001
                values = None
                err = e
            else:
                err = None
            if values and host:
                host.fails = 0
                host.last_ok = time.time()
                out[dev_id] = values
            elif host:
                host.fails += 1
                if host.fails >= MAX_FAILS:
                    log.info("leitura local: %s não responde em %s (%s); volta para a nuvem",
                             by_id[dev_id].name, host.ip, err or "sem dados")
                    self.hosts.pop(dev_id, None)
                    self._last_discover = 0.0  # procura de novo (pode ter mudado de IP)
        return out

    def _read_one(self, host: _Host, device) -> dict | None:
        dps_map = self.dp_map(device)
        measure_ids = [int(k) for k, c in dps_map.items() if c in MEASURE_CODES]
        if measure_ids:
            # pede uma nova medição; a resposta da tomada chega na própria leitura de status
            host.dev.updatedps(measure_ids, nowait=True)
        dps: dict = {}
        for _ in range(2):  # às vezes vem só o DP que mudou: lê de novo para completar
            st = host.dev.status()
            if not isinstance(st, dict) or not isinstance(st.get("dps"), dict):
                break
            dps.update(st["dps"])
            if all(str(i) in dps for i in measure_ids):
                break
        values = {dps_map[k]: v for k, v in dps.items() if k in dps_map}
        return values or None

    def info(self) -> dict[str, dict]:
        return {dev_id: {"ip": h.ip, "version": h.version, "last_ok": h.last_ok}
                for dev_id, h in self.hosts.items()}
