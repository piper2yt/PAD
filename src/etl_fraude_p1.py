"""Módulo ETL y Feature Engineering Anti-Leakage para la Pregunta 1 (Predicción de Fraude).

Equipo: Lavanderia de Datos (ITESO - Programación para el Análisis de Datos)
Autor: Gustavo Gael Pérez Jiménez
Entradas:  data/raw_data/{transactions_data.csv, train_fraud_labels.json, cards_data.csv, users_data.csv}
Salidas:   data/procesamiento_data/p1_fraude_2014_2019.parquet

REGLA DE DOCUMENTACIÓN DEL EQUIPO:
Cada función documenta qué hace, por qué se implementó así (criterio de ingeniería/negocio)
y sus entradas/salidas para garantizar reproducibilidad y bajo consumo de RAM.
"""

from __future__ import annotations

import gc
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC", "PR",
}


def limpiar_moneda(serie: pd.Series) -> pd.Series:
    """Convierte cadenas monetarias con '$' y comas a float32 determinista.

    Qué hace: Elimina espacios, '$' y ',' y convierte a flotante de 32 bits.
    Por qué se implementó así: En Kaggle los montos vienen como texto ('$14.57', '$-77.00');
    usar float32 reduce a la mitad el uso de RAM respecto a float64 sin perder precisión en USD.
    """
    return pd.to_numeric(
        serie.astype(str).str.strip().str.replace("$", "", regex=False).str.replace(",", "", regex=False),
        errors="coerce",
    ).astype("float32")


def calcular_ventanas_pasadas(
    group_ids: np.ndarray,
    timestamps: np.ndarray,
    amounts: np.ndarray,
    window_sec: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Calcula conteo y suma de montos en [t_i - window_sec, t_i) estrictamente en el pasado.

    Qué hace: Para cada transacción i dentro de su grupo (tarjeta o cliente), cuenta
    cuántas transacciones ocurrieron en la ventana previa y suma sus montos absolutos,
    EXCLUYENDO la transacción actual i y cualquier evento futuro (tau < t_i).
    Por qué se implementó así: Evita fuga de datos temporal (Data Leakage) y usa búsqueda
    binaria + sumas prefijas en NumPy (O(N log N)) para procesar 8.1M de filas en ~2 segundos.
    """
    n = len(timestamps)
    counts = np.zeros(n, dtype=np.int32)
    amt_sums = np.zeros(n, dtype=np.float32)

    boundaries = np.flatnonzero(np.diff(group_ids)) + 1
    starts = np.concatenate(([0], boundaries))
    ends = np.concatenate((boundaries, [n]))

    for s, e in zip(starts, ends):
        t_g = timestamps[s:e]
        a_g = amounts[s:e]
        prefix = np.empty(e - s + 1, dtype=np.float64)
        prefix[0] = 0.0
        np.cumsum(a_g, out=prefix[1:])
        left = np.searchsorted(t_g, t_g - window_sec, side="left")
        idx = np.arange(e - s)
        counts[s:e] = idx - left
        amt_sums[s:e] = (prefix[idx] - prefix[left]).astype(np.float32)

    return counts, amt_sums


def ejecutar_etl_pregunta_1(
    project_root: Path | None = None,
    force_rebuild: bool = False,
) -> Path:
    """Ejecuta el pipeline ETL completo (Extract -> Transform -> Load) a formato Parquet.

    Qué hace:
      1. Extract: Lee etiquetas JSON, users_data, cards_data y transactions_data por bloques
         (chunksize=500,000, usecols selectivo) filtrando la ventana acordada 2014-2019.
      2. Transform: Audita y limpia tipos/caracteres, elimina columnas de varianza cero
         (`card_on_dark_web`), construye variables de historial previo (tau < t_i) sin fuga
         de datos y enriquece con atributos de tarjeta y cliente vía mapeo en memoria baja.
      3. Load: Guarda el dataset analítico etiquetado en `data/procesamiento_data/p1_fraude_2014_2019.parquet`.
    Por qué se implementó así: Evita saturar la RAM (sin merges que dupliquen DataFrames
    de 5.4M de filas ni columnas string redundantes) y desacopla el ETL del entrenamiento ML.
    """
    if project_root is None:
        project_root = Path(__file__).resolve().parent.parent

    raw_dir = project_root / "data" / "raw_data"
    proc_dir = project_root / "data" / "procesamiento_data"
    proc_dir.mkdir(parents=True, exist_ok=True)
    out_path = proc_dir / "p1_fraude_2014_2019.parquet"

    if out_path.exists() and not force_rebuild:
        print(f"[CACHE] Dataset limpio ya existe en: {out_path}")
        return out_path

    t0 = time.perf_counter()

    # -------------------------------------------------------------------------
    # 1. EXTRACT: Etiquetas de fraude, usuarios y tarjetas
    # -------------------------------------------------------------------------
    with open(raw_dir / "train_fraud_labels.json", "r", encoding="utf-8") as f:
        raw_labels = json.load(f)["target"]
    labels_map = {int(k): (1 if v == "Yes" else 0) for k, v in raw_labels.items()}
    del raw_labels
    print(f"[{time.perf_counter() - t0:5.1f}s] Etiquetas cargadas: {len(labels_map):,}")

    # Usuarios (2,000 filas, 0 nulos confirmados en auditoría)
    users = pd.read_csv(
        raw_dir / "users_data.csv",
        usecols=[
            "id", "current_age", "gender", "yearly_income",
            "total_debt", "credit_score", "num_credit_cards",
        ],
    ).rename(columns={"id": "client_id"})
    users["yearly_income"] = limpiar_moneda(users["yearly_income"])
    users["total_debt"] = limpiar_moneda(users["total_debt"])
    users["debt_to_income"] = (users["total_debt"] / (users["yearly_income"] + 1.0)).astype("float32")
    users["gender_is_male"] = (users["gender"].astype(str).str.strip() == "Male").astype("int8")
    users = users.set_index("client_id")

    # Tarjetas (6,146 filas, 0 nulos; descartamos `card_on_dark_web` por varianza 0: 100% 'No')
    cards = pd.read_csv(
        raw_dir / "cards_data.csv",
        usecols=[
            "id", "card_brand", "card_type", "has_chip",
            "credit_limit", "year_pin_last_changed", "card_on_dark_web",
        ],
    ).rename(columns={"id": "card_id"})
    assert cards["card_on_dark_web"].nunique() == 1, "Se esperaba varianza cero en card_on_dark_web"
    cards = cards.drop(columns=["card_on_dark_web"])
    cards["credit_limit"] = limpiar_moneda(cards["credit_limit"])
    cards["has_chip_flag"] = (cards["has_chip"].astype(str).str.strip().str.upper() == "YES").astype("int8")
    brand_map = {"Mastercard": 0, "Visa": 1, "Amex": 2, "Discover": 3}
    type_map = {"Debit": 0, "Credit": 1, "Debit (Prepaid)": 2}
    cards["card_brand_code"] = cards["card_brand"].str.strip().map(brand_map).fillna(-1).astype("int8")
    cards["card_type_code"] = cards["card_type"].str.strip().map(type_map).fillna(-1).astype("int8")
    cards = cards.set_index("card_id")

    # -------------------------------------------------------------------------
    # 2. EXTRACT + LIMPIEZA AL VUELO POR BLOQUES (transactions_data.csv, 2014-2019)
    # -------------------------------------------------------------------------
    # Nota anti-leakage: Conservamos temporalmente TODAS las transacciones 2014-2019
    # (etiquetadas y no etiquetadas) para reconstruir el historial real del cliente
    # sin usar nunca la etiqueta `is_fraud`. Filtramos a etiquetadas al final.
    usecols_tx = [
        "id", "date", "client_id", "card_id", "amount",
        "use_chip", "merchant_id", "merchant_state", "mcc", "errors",
    ]
    chip_map = {"Swipe Transaction": 0, "Chip Transaction": 1, "Online Transaction": 2}
    state_vocab: dict[str, int] = {"ONLINE_OR_UNKNOWN": 0}

    chunks: list[pd.DataFrame] = []
    for chunk in pd.read_csv(raw_dir / "transactions_data.csv", usecols=usecols_tx, chunksize=500_000):
        yrs = chunk["date"].str.slice(0, 4)
        sub = chunk.loc[(yrs >= "2014") & (yrs <= "2019")].copy()
        if sub.empty:
            continue

        # Conversión estricta de tipos y extracción inmediata de flags (sin retener strings pesados)
        out = pd.DataFrame(index=sub.index)
        out["id"] = sub["id"].astype("int32")
        dt = pd.to_datetime(sub["date"], format="%Y-%m-%d %H:%M:%S", errors="coerce")
        out["ts_sec"] = (dt.astype("int64") // 10**9).astype("int64")
        out["tx_year"] = dt.dt.year.astype("int16")
        out["tx_month"] = dt.dt.month.astype("int8")
        out["tx_hour"] = dt.dt.hour.astype("int8")
        out["tx_dayofweek"] = dt.dt.dayofweek.astype("int8")

        out["client_id"] = sub["client_id"].astype("int32")
        out["card_id"] = sub["card_id"].astype("int32")
        out["merchant_id"] = sub["merchant_id"].astype("int32")
        out["mcc"] = sub["mcc"].astype("int16")
        out["amount"] = limpiar_moneda(sub["amount"])

        # Canal de pago (Swipe=0, Chip=1, Online=2)
        out["use_chip_code"] = sub["use_chip"].astype(str).str.strip().map(chip_map).fillna(-1).astype("int8")
        out["is_online_tx"] = (out["use_chip_code"] == 2).astype("int8")

        # Nulo estructural en merchant_state (= 100% transacciones ONLINE) y origen extranjero
        state_clean = sub["merchant_state"].fillna("ONLINE_OR_UNKNOWN").astype(str).str.strip()
        out["state_is_missing"] = sub["merchant_state"].isna().astype("int8")
        out["is_foreign_state"] = (~state_clean.isin(US_STATES | {"ONLINE_OR_UNKNOWN"})).astype("int8")
        for st in state_clean.unique():
            if st not in state_vocab:
                state_vocab[st] = len(state_vocab)
        out["state_code"] = state_clean.map(state_vocab).astype("int16")

        # Errores transaccionales (nulo = sin error técnico)
        err_not_null = sub["errors"].notna()
        out["has_error"] = err_not_null.astype("int8")
        err_str = sub["errors"].fillna("").astype(str)
        out["err_bad_cvv"] = err_str.str.contains("Bad CVV", regex=False).astype("int8")
        out["err_bad_pin"] = err_str.str.contains("Bad PIN", regex=False).astype("int8")
        out["err_bad_exp"] = err_str.str.contains("Bad Expiration", regex=False).astype("int8")
        out["err_bad_card"] = err_str.str.contains("Bad Card Number", regex=False).astype("int8")
        out["err_insuff_bal"] = err_str.str.contains("Insufficient Balance", regex=False).astype("int8")

        # Variable objetivo (-1 si no está etiquetada en train_fraud_labels.json)
        out["is_fraud"] = out["id"].map(labels_map).fillna(-1).astype("int8")

        chunks.append(out)

    df = pd.concat(chunks, ignore_index=True)
    del chunks, labels_map
    gc.collect()
    print(f"[{time.perf_counter() - t0:5.1f}s] Transacciones 2014-2019 en RAM compacta: {len(df):,} filas ({df.memory_usage(deep=True).sum() / 1e6:.0f} MB)")

    # -------------------------------------------------------------------------
    # 3. TRANSFORM: FEATURE ENGINEERING ESTRICTAMENTE HACIA EL PASADO (tau < t_i)
    # -------------------------------------------------------------------------
    # A) Comportamiento histórico a nivel TARJETA (orden cronológico estricto)
    df = df.sort_values(["card_id", "ts_sec", "id"], kind="mergesort").reset_index(drop=True)
    ts_arr = df["ts_sec"].to_numpy()
    card_arr = df["card_id"].to_numpy()
    amt_abs_arr = np.abs(df["amount"].to_numpy(dtype=np.float32))

    # Velocidad (ráfagas): 10 min (card testing), 1 hora, 24 horas y 7 días previos
    df["card_tx_count_10m"], df["card_amt_sum_10m"] = calcular_ventanas_pasadas(card_arr, ts_arr, amt_abs_arr, 600)
    df["card_tx_count_1h"], df["card_amt_sum_1h"] = calcular_ventanas_pasadas(card_arr, ts_arr, amt_abs_arr, 3600)
    df["card_tx_count_24h"], df["card_amt_sum_24h"] = calcular_ventanas_pasadas(card_arr, ts_arr, amt_abs_arr, 86400)
    df["card_tx_count_7d"], df["card_amt_sum_7d"] = calcular_ventanas_pasadas(card_arr, ts_arr, amt_abs_arr, 7 * 86400)

    # Transiciones inmediatas respecto a la transacción anterior de la misma tarjeta
    same_card = df["card_id"] == df["card_id"].shift(1)
    df["card_secs_since_prev"] = np.where(same_card, df["ts_sec"] - df["ts_sec"].shift(1), np.nan).astype("float32")
    df["card_prev_was_error"] = np.where(same_card, df["has_error"].shift(1), 0).astype("int8")
    df["card_state_changed"] = np.where(same_card, (df["state_code"] != df["state_code"].shift(1)).astype("int8"), 0).astype("int8")

    # Estadísticas históricas expansivas de la tarjeta (excluyendo fila actual: cumsum - x_i)
    g_card = df.groupby("card_id", sort=False)
    card_prev_n = g_card.cumcount().astype("float64")
    amt_f64 = df["amount"].astype("float64")
    card_prev_sum = g_card["amount"].cumsum().astype("float64") - amt_f64
    card_prev_sq = (amt_f64 ** 2).groupby(df["card_id"], sort=False).cumsum() - (amt_f64 ** 2)

    df["card_prev_tx_count"] = card_prev_n.astype("int32")
    df["card_prev_mean_amt"] = np.where(card_prev_n > 0, card_prev_sum / np.maximum(card_prev_n, 1.0), np.nan).astype("float32")
    card_var = np.where(
        card_prev_n > 1,
        np.maximum((card_prev_sq - (card_prev_sum ** 2) / np.maximum(card_prev_n, 1.0)) / np.maximum(card_prev_n - 1.0, 1.0), 0.0),
        np.nan,
    )
    df["card_prev_std_amt"] = np.sqrt(card_var).astype("float32")

    # Tasas históricas previas de canal Online, origen extranjero y errores por tarjeta
    card_prev_online = df["is_online_tx"].groupby(df["card_id"], sort=False).cumsum() - df["is_online_tx"]
    card_prev_foreign = df["is_foreign_state"].groupby(df["card_id"], sort=False).cumsum() - df["is_foreign_state"]
    card_prev_err = df["has_error"].groupby(df["card_id"], sort=False).cumsum() - df["has_error"]

    df["card_prev_online_rate"] = np.where(card_prev_n > 0, card_prev_online / np.maximum(card_prev_n, 1.0), np.nan).astype("float32")
    df["card_prev_foreign_rate"] = np.where(card_prev_n > 0, card_prev_foreign / np.maximum(card_prev_n, 1.0), np.nan).astype("float32")
    df["card_prev_error_rate"] = np.where(card_prev_n > 0, card_prev_err / np.maximum(card_prev_n, 1.0), np.nan).astype("float32")

    # Novedad histórica (¿la tarjeta ya había comprado antes en este comercio / MCC / estado?)
    df["card_seen_merchant_before"] = (df.groupby(["card_id", "merchant_id"], sort=False).cumcount() > 0).astype("int8")
    df["card_seen_mcc_before"] = (df.groupby(["card_id", "mcc"], sort=False).cumcount() > 0).astype("int8")
    df["card_seen_state_before"] = (df.groupby(["card_id", "state_code"], sort=False).cumcount() > 0).astype("int8")
    print(f"[{time.perf_counter() - t0:5.1f}s] Variables históricas a nivel tarjeta completadas")

    # B) Comportamiento histórico a nivel CLIENTE (puede tener varias tarjetas)
    df = df.sort_values(["client_id", "ts_sec", "id"], kind="mergesort").reset_index(drop=True)
    cli_arr = df["client_id"].to_numpy()
    ts_arr = df["ts_sec"].to_numpy()
    amt_abs_arr = np.abs(df["amount"].to_numpy(dtype=np.float32))

    df["client_tx_count_24h"], df["client_amt_sum_24h"] = calcular_ventanas_pasadas(cli_arr, ts_arr, amt_abs_arr, 86400)
    same_cli = df["client_id"] == df["client_id"].shift(1)
    df["client_secs_since_prev"] = np.where(same_cli, df["ts_sec"] - df["ts_sec"].shift(1), np.nan).astype("float32")

    g_cli = df.groupby("client_id", sort=False)
    cli_prev_n = g_cli.cumcount().astype("float64")
    cli_prev_sum = g_cli["amount"].cumsum().astype("float64") - df["amount"].astype("float64")
    df["client_prev_mean_amt"] = np.where(cli_prev_n > 0, cli_prev_sum / np.maximum(cli_prev_n, 1.0), np.nan).astype("float32")
    print(f"[{time.perf_counter() - t0:5.1f}s] Variables históricas a nivel cliente completadas")

    # C) Filtrar AHORA a transacciones con etiqueta supervisada (is_fraud in {0, 1})
    df = df.loc[df["is_fraud"] >= 0].copy().reset_index(drop=True)
    gc.collect()

    # D) Variables de desviación conductual (comparando transacción actual vs. línea base histórica)
    df["amt_abs"] = np.abs(df["amount"]).astype("float32")
    df["is_negative_amt"] = (df["amount"] < 0).astype("int8")
    df["amt_to_card_mean_ratio"] = (df["amt_abs"] / (np.abs(df["card_prev_mean_amt"]) + 1.0)).astype("float32")
    df["amt_zscore_card"] = ((df["amount"] - df["card_prev_mean_amt"]) / (df["card_prev_std_amt"] + 1.0)).astype("float32")
    df["amt_to_client_mean_ratio"] = (df["amt_abs"] / (np.abs(df["client_prev_mean_amt"]) + 1.0)).astype("float32")
    df["online_surprise"] = (df["is_online_tx"] - df["card_prev_online_rate"].fillna(0.0)).astype("float32")
    df["foreign_surprise"] = (df["is_foreign_state"] - df["card_prev_foreign_rate"].fillna(0.0)).astype("float32")
    df["is_night_tx"] = ((df["tx_hour"] >= 0) & (df["tx_hour"] <= 5)).astype("int8")
    df["is_weekend"] = (df["tx_dayofweek"] >= 5).astype("int8")

    # E) Cruce eficiente (LEFT JOIN vía .map sobre índices) con cards y users — cero duplicación de RAM
    for col in ["credit_limit", "has_chip_flag", "card_brand_code", "card_type_code", "year_pin_last_changed"]:
        df[col] = df["card_id"].map(cards[col])

    for col in ["current_age", "gender_is_male", "yearly_income", "total_debt", "debt_to_income", "credit_score", "num_credit_cards"]:
        df[col] = df["client_id"].map(users[col])

    df["amt_to_credit_limit"] = (df["amt_abs"] / (df["credit_limit"] + 1.0)).astype("float32")
    df["amt_24h_to_credit_limit"] = ((df["card_amt_sum_24h"] + df["amt_abs"]) / (df["credit_limit"] + 1.0)).astype("float32")
    df["years_since_pin_change"] = (df["tx_year"] - df["year_pin_last_changed"]).astype("int16")

    # Reordenar cronológicamente globalmente y limpiar columnas auxiliares de índice
    df = df.sort_values(["ts_sec", "id"], kind="mergesort").reset_index(drop=True)
    df = df.drop(columns=["ts_sec", "state_code", "year_pin_last_changed"])

    # -------------------------------------------------------------------------
    # 4. LOAD: Persistencia en formato columnar Parquet
    # -------------------------------------------------------------------------
    df.to_parquet(out_path, index=False)
    sz_mb = out_path.stat().st_size / (1024 * 1024)
    print(
        f"[{time.perf_counter() - t0:5.1f}s] LOAD COMPLETADO: {len(df):,} filas x {df.shape[1]} columnas "
        f"| Fraudes: {int(df['is_fraud'].sum()):,} ({df['is_fraud'].mean() * 100:.4f}%) "
        f"| Archivo: {out_path.name} ({sz_mb:.1f} MB)"
    )
    return out_path


if __name__ == "__main__":
    ejecutar_etl_pregunta_1(force_rebuild=True)
