"""Histórico de consumo (MySQL quando configurado, senão SQLite local).

A API de compartilhamento não expõe o histórico de energia da nuvem, então o
painel grava as leituras que recebe (MQTT em tempo real + polling periódico) e
calcula o consumo a partir delas:

* ``samples``: potência/tensão/corrente instantâneas.
* ``energy_reports``: incrementos de ``add_ele`` reportados pelo dispositivo
  (nas tomadas Tuya, cada relatório de ``add_ele`` é o delta desde o anterior).
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from pathlib import Path

from sqlalchemy import delete, insert, select

from .db import database_url, device_parents, energy_reports, make_engine, migrate, samples

log = logging.getLogger("tuya-dash")

SAMPLE_S = 5  # intervalo das leituras de potência (polling do status)
MAX_HOLD_S = 30 * 60  # não estende uma leitura de potência por mais de 30 min


class EnergyStore:
    def __init__(self, data_dir: Path):
        self._lock = threading.Lock()
        self._bcache: dict[tuple[str, float], dict[float, tuple | None]] = {}
        self._hcache: dict[str, tuple[float, float, dict[float, float]]] = {}  # id -> (início, horas fechadas até, kWh/h)
        self.error: str | None = None
        url, self.kind = database_url(data_dir)
        try:
            self.engine = make_engine(url)
            migrate(self.engine)
        except Exception as e:  # noqa: BLE001
            if self.kind != "mysql":
                raise
            self.error = f"MySQL indisponível ({e.__class__.__name__}); usando SQLite local"
            log.warning("%s: %s", self.error, e)
            from sqlalchemy.engine import URL
            self.kind = "sqlite"
            self.engine = make_engine(URL.create("sqlite", database=str(data_dir / "energy.db")))
            migrate(self.engine)
        log.info("histórico de energia em %s (%s)", self.kind, self.engine.url.render_as_string(hide_password=True))
        self._import_legacy(data_dir / "energy.sqlite3")
        self._parents: dict[str, str] = dict(self._q(select(device_parents.c.device_id, device_parents.c.parent_id)))

    def _import_legacy(self, path: Path):
        """Importa uma vez o SQLite da primeira versão do painel (sem migrações)."""
        if not path.exists():
            return
        src = sqlite3.connect(path)
        rows_s = src.execute("SELECT device_id, ts, power_w, voltage_v, current_a FROM samples").fetchall()
        rows_e = src.execute("SELECT device_id, ts, kwh FROM energy_reports").fetchall()
        src.close()
        keys_s = ("device_id", "ts", "power_w", "voltage_v", "current_a")
        with self.engine.begin() as c:
            if rows_s:
                c.execute(insert(samples), [dict(zip(keys_s, r)) for r in rows_s])
            for r in rows_e:
                c.execute(self._insert_ignore(energy_reports), dict(zip(("device_id", "ts", "kwh"), r)))
        path.rename(path.with_suffix(".migrated"))
        log.info("importadas %d leituras e %d relatórios do SQLite antigo", len(rows_s), len(rows_e))

    def _insert_ignore(self, table):
        return insert(table).prefix_with("OR IGNORE" if self.kind == "sqlite" else "IGNORE")

    def _q(self, stmt, params=None):
        # SQLite precisa de um escritor por vez; o MySQL/MariaDB atende em paralelo e a
        # trava só faria uma consulta longa (o mês) segurar as outras (hoje, ao vivo).
        with (self._lock if self.kind != "mysql" else contextlib.nullcontext()), self.engine.begin() as c:
            res = c.execute(stmt, params) if params is not None else c.execute(stmt)
            return [tuple(r) for r in res] if res.returns_rows else []

    def add_sample(self, device_id: str, power_w, voltage_v, current_a, ts: float | None = None):
        if power_w is None and voltage_v is None and current_a is None:
            return
        self._q(insert(samples).values(device_id=device_id, ts=ts or time.time(),
                                       power_w=power_w, voltage_v=voltage_v, current_a=current_a))
        if ts and ts < time.time() - 120:  # leitura antiga (importada da nuvem): refaz o cache
            for k in [k for k in self._bcache if k[0] == device_id]:
                del self._bcache[k]
            self._hcache.pop(device_id, None)

    def add_energy(self, device_id: str, kwh: float, ts: float):
        if kwh is None or kwh <= 0:
            return
        self._q(self._insert_ignore(energy_reports).values(device_id=device_id, ts=ts, kwh=kwh))

    def earliest_sample(self, device_id: str) -> float | None:
        from sqlalchemy import func, select
        rows = self._q(select(func.min(samples.c.ts)).where(samples.c.device_id == device_id))
        return rows[0][0] if rows and rows[0][0] is not None else None

    def add_samples_bulk(self, rows: list[dict]):
        """rows: [{device_id, ts, power_w, voltage_v, current_a}] — sem dedup."""
        if rows:
            self._q(insert(samples), rows)

    # ------------------------------------------------------- tomadas aninhadas
    def parents(self) -> dict[str, str]:
        """device_id -> parent_id (a tomada de fora, cuja medição já inclui esta)."""
        return dict(self._parents)

    def set_parent(self, device_id: str, parent_id: str | None):
        self._q(delete(device_parents).where(device_parents.c.device_id == device_id))
        if parent_id:
            self._q(insert(device_parents).values(device_id=device_id, parent_id=parent_id))
            self._parents[device_id] = parent_id
        else:
            self._parents.pop(device_id, None)

    # ------------------------------------------------------------------ leitura
    def series(self, device_id: str, since: float, buckets: int = 96, width: float | None = None) -> dict:
        """Série de potência agregada em ``buckets`` intervalos + kWh por intervalo.
        A agregação é feita no banco (um dia são ~17 mil leituras por tomada; 30 dias,
        meio milhão): volta uma linha por intervalo."""
        now = time.time()
        width = width or max((now - since) / buckets, 1)
        rows = self._bucket_rows(device_id, since, width, buckets)
        reports = self._q(
            select(energy_reports.c.ts, energy_reports.c.kwh)
            .where(energy_reports.c.device_id == device_id, energy_reports.c.ts >= since)
        )
        last_v = self._q(
            select(samples.c.voltage_v)
            .where(samples.c.device_id == device_id, samples.c.ts >= since, samples.c.voltage_v.is_not(None))
            .order_by(samples.c.ts.desc()).limit(1)
        )

        est: list[float | None] = [None] * buckets
        avg_power: list[float | None] = [None] * buckets
        covered_total, count, peak = 0.0, 0, None
        for bi, avg, n, t0, t1, mx in rows:
            bi = int(bi)
            if not 0 <= bi < buckets or avg is None:
                continue
            # tempo coberto: leituras a cada ~5 s, limitado ao intervalo e ao vão entre a 1ª e a última
            cov = min(width, float(t1) - float(t0) + SAMPLE_S, int(n) * SAMPLE_S * 2)
            avg_power[bi] = round(float(avg), 2)
            est[bi] = round(float(avg) * cov / 3_600_000, 5)
            covered_total += cov
            count += int(n)
            peak = float(mx) if peak is None else max(peak, float(mx))

        measured = [0.0] * buckets
        for t, kwh in reports:
            measured[min(int((t - since) // width), buckets - 1)] += kwh

        return {
            "since": since,
            "until": now,
            "bucket_seconds": width,
            "avg_power_w": avg_power,
            "kwh_estimated": est,
            "kwh_measured": [round(v, 5) for v in measured],
            "total_kwh_estimated": round(sum(v or 0 for v in est), 4),
            "coverage_s": round(covered_total),
            "total_kwh_measured": round(sum(measured), 4),
            "has_measured": bool(reports),
            "peak_power_w": peak,
            "samples": count,
            "last_voltage_v": last_v[0][0] if last_v else None,
        }

    def _bucket_rows(self, device_id: str, since: float, width: float, buckets: int) -> list[tuple]:
        """(índice, média W, nº leituras, 1º ts, último ts, máx W) por intervalo.
        Intervalos fechados ficam em memória por (tomada, largura) quando a grade é
        fixa (``since`` múltiplo de ``width``); só o resto é agregado no banco."""
        from sqlalchemy import Integer, cast, func
        key = (device_id, width)
        grid = abs(since / width - round(since / width)) < 1e-6
        cache = self._bcache.setdefault(key, {}) if grid else {}
        start = since
        while grid and start in cache:
            start += width
        x = (samples.c.ts - start) / width
        b = (func.floor(x) if self.kind == "mysql" else cast(x, Integer)).label("b")
        fresh = self._q(
            select(b, func.avg(samples.c.power_w), func.count(samples.c.power_w),
                   func.min(samples.c.ts), func.max(samples.c.ts), func.max(samples.c.power_w))
            .where(samples.c.device_id == device_id, samples.c.ts >= start, samples.c.power_w.is_not(None))
            .group_by(b)
        )
        got = {start + int(r[0]) * width: r[1:] for r in fresh}
        if grid:
            open_from = (time.time() // width) * width  # intervalo em andamento não entra no cache
            t = start
            while t < open_from:
                cache[t] = got.get(t)  # None = intervalo fechado sem leitura
                t += width
            for t in [t for t in cache if t < since - 45 * 86400]:
                del cache[t]
        out = []
        for i in range(buckets):
            t = since + i * width
            r = cache.get(t) if t in cache else got.get(t)
            if r is not None:
                out.append((i, *r))
        return out

    def hourly_kwh(self, device_id: str, since: float, hours: int) -> list[float | None]:
        """kWh por hora desde ``since`` (alinhado à hora). Usa o medido pela tomada se
        houver; senão estima pela potência média da hora vezes o tempo coberto.
        None = hora sem dado."""
        rep = self._hour_reports(device_id, since)
        out: list[float | None] = [None] * hours
        if rep:
            first = int((min(rep) - since) // 3600)
            for i in range(max(first, 0), hours):
                out[i] = rep.get(since + i * 3600, 0.0)
            return out
        est = self._hour_estimates(device_id, since)
        for i in range(hours):
            out[i] = est.get(since + i * 3600)
        return out

    def _hour_expr(self, col, since: float):
        from sqlalchemy import Integer, cast, func
        x = (col - since) / 3600
        return (func.floor(x) if self.kind == "mysql" else cast(x, Integer)).label("h")

    def _hour_reports(self, device_id: str, since: float) -> dict[float, float]:
        """Relatórios medidos por hora. Tabela pequena: sempre consultada (a importação
        da nuvem chega atrasada e não precisa invalidar nada)."""
        from sqlalchemy import func
        h = self._hour_expr(energy_reports.c.ts, since)
        rows = self._q(select(h, func.sum(energy_reports.c.kwh))
                       .where(energy_reports.c.device_id == device_id, energy_reports.c.ts >= since)
                       .group_by(h))
        return {since + int(i) * 3600: float(k or 0) for i, k in rows}

    def _hour_estimates(self, device_id: str, since: float) -> dict[float, float]:
        """Energia estimada pela potência, por hora. Horas fechadas ficam em memória e
        cada chamada só consulta as horas novas (as leituras não chegam atrasadas)."""
        from sqlalchemy import func
        base, upto, data = self._hcache.get(device_id, (None, None, {}))
        if base is None or since < base or (since - base) % 3600:
            base, upto, data = since, since, {}  # 1ª vez (ou janela maior): lê tudo
        h = self._hour_expr(samples.c.ts, upto)
        rows = self._q(select(h, func.avg(samples.c.power_w), func.min(samples.c.ts), func.max(samples.c.ts))
                       .where(samples.c.device_id == device_id, samples.c.ts >= upto, samples.c.power_w.is_not(None))
                       .group_by(h))
        fresh = {upto + int(i) * 3600: float(a) * min(3600.0, float(t1) - float(t0) + 5) / 3_600_000
                 for i, a, t0, t1 in rows if a is not None}
        cur_hour = base + ((time.time() - base) // 3600) * 3600
        data = {**data, **{k: v for k, v in fresh.items() if k < cur_hour}}
        self._hcache[device_id] = (base, max(upto, cur_hour), data)
        return {k: v for k, v in {**data, **fresh}.items() if k >= since}

    def totals(self, device_ids: list[str], since: float) -> dict[str, float]:
        out = {}
        for d in device_ids:
            s = self.series(d, since, buckets=24)
            out[d] = s["total_kwh_measured"] if s["has_measured"] else s["total_kwh_estimated"]
        return out

    def prune(self, keep_days: int = 400):
        cutoff = time.time() - keep_days * 86400
        self._q(delete(samples).where(samples.c.ts < cutoff))
