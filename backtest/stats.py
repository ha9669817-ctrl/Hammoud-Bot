"""إحصاءات نتيجة الاختبار: نسبة الربح/الخسارة، أقصى تراجع، معامل الربح، وسلاسل الخسائر."""


def downsample(seq, limit):
    if len(seq) <= limit:
        return list(seq)
    step = len(seq) / limit
    out = [seq[int(i * step)] for i in range(limit)]
    out[-1] = seq[-1]
    return out


def compute(engine):
    tr = engine.closed
    wins = [t["profit"] for t in tr if t["profit"] > 0]
    losses = [t["profit"] for t in tr if t["profit"] < 0]
    gp, gl = sum(wins), -sum(losses)
    n = len(tr)
    streak = worst = 0
    for t in tr:
        streak = streak + 1 if t["profit"] < 0 else 0
        worst = max(worst, streak)
    start, end = engine.start_balance, engine.balance
    return {
        "start_balance": start, "final_balance": round(end, 4), "net": round(end - start, 4),
        "net_pct": round((end - start) / start * 100.0, 2) if start else 0.0,
        "trades": n, "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / n * 100.0, 2) if n else 0.0,
        "loss_rate": round(len(losses) / n * 100.0, 2) if n else 0.0,
        "gross_profit": round(gp, 4), "gross_loss": round(-gl, 4),
        "profit_factor": round(gp / gl, 3) if gl else (None if not gp else 999.0),
        "avg_win": round(gp / len(wins), 4) if wins else 0.0,
        "avg_loss": round(-gl / len(losses), 4) if losses else 0.0,
        "best_trade": round(max(wins), 4) if wins else 0.0, "worst_trade": round(min(losses), 4) if losses else 0.0,
        "expected_payoff": round((end - start) / n, 4) if n else 0.0,
        "max_dd_abs": round(engine.max_dd_abs, 4), "max_dd_pct": round(engine.max_dd_pct, 2),
        "max_consec_losses": worst, "blown": engine.blown,
        "currency": "USC" if engine.cent else "USD",
    }
