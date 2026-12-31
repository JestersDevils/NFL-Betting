"""Command-line tasks.

    python manage.py refresh [--odds] [--experts]   pull all sources, predict, grade
    python manage.py backfill [SEASON]              build graded history for completed games
    python manage.py grade                          re-grade finished games
    python manage.py train-lstm [SEEDS]             retrain the live LSTM game model (needs torch: pip install torch)
    python manage.py lstm-backtest [--redo]         walk-forward weekly LSTM backtest, 2025-26 (needs torch)
    python manage.py lstm-holdout                   one-off 80/10/10 LSTM study (needs torch)
    python manage.py inplay-backtest [model ...]    in-game prices, network + trees, Monte Carlo policy search, 2026 backtest
                                                    (models: inplay inplay_gbt inplay_rf inplay_tree; default all)
    python manage.py exit-test [pregame|ingame|orders]
                                                    replay take-profit / stop-loss pairs on real Kalshi prices with a
                                                    Monte Carlo bootstrap; results on the Exit test page
    python manage.py history [export|compact|restore|summary]
                                                    price / odds history archive in data/history (Parquet, DuckDB);
                                                    default: export new rows, then show the summary
"""
import sys

from nflbet import create_app
from nflbet.services import backfill, grading, refresh


def main(argv):
    create_app()  # ensures the DB schema exists
    cmd = argv[1] if len(argv) > 1 else "refresh"
    if cmd == "refresh":
        print(refresh.refresh_all(force_odds="--odds" in argv, force_experts="--experts" in argv))
        from nflbet import db
        for s in db.query("SELECT * FROM source_status ORDER BY source"):
            print(f"  [{'OK ' if s['ok'] else 'ERR'}] {s['source']}: {s['message']}")
    elif cmd == "backfill":
        print(backfill.backfill(int(argv[2]) if len(argv) > 2 else None))
    elif cmd == "grade":
        print(grading.grade_all())
    elif cmd == "train-lstm":
        from nflbet.model import lstm
        lstm.train(seeds=int(argv[2]) if len(argv) > 2 else 3)
    elif cmd == "lstm-backtest":
        from nflbet.model import lstm
        lstm.backtest_weeks(redo="--redo" in argv)
    elif cmd == "inplay-backtest":
        from nflbet.model import inplay
        inplay.collect_ticks()
        if inplay.current(inplay.STATE_W) is None:
            inplay.train_state(2025)
        inplay.run_backtest(models=[a for a in argv[2:] if a in inplay.MODELS] or None)
    elif cmd == "exit-test":
        from nflbet.trading import exitlab
        res = exitlab.run({"entry": argv[2] if len(argv) > 2 and argv[2] in exitlab.ENTRIES else "pregame"})
        b = res["best"]
        for name, sc in res["scopes"].items():
            hold = next(r for r in sc["pairs"] if (r["tp"], r["sl"]) == (0, 0))
            top = sorted(sc["pairs"], key=lambda r: -r["roi"])[:5]
            print(f"{name}: {sc['trades']} trades, {sc['games']} games; hold {hold['roi'] * 100:+.1f}%; best "
                  + ", ".join(f"TP {r['tp']}/SL {r['sl']} {r['roi'] * 100:+.1f}%" for r in top))
        print(f"picked on {exitlab.FIT}: TP {b['tp']} / SL {b['sl']}"
              + (f"; on {exitlab.TEST} {b['test']['roi'] * 100:+.1f}% vs hold {b['test_hold']['roi'] * 100:+.1f}%" if b["test"] else ""))
    elif cmd == "history":
        from nflbet import history
        what = argv[2] if len(argv) > 2 else "export"
        if what == "export":
            print(history.export_all())
        elif what == "compact":
            print(history.compact())
        elif what == "restore":
            print(history.restore())
        for r in history.summary():
            span = f"{r['months'][0]} to {r['months'][1]}" if r["months"] else "-"
            print(f"  {r['table']:<18} {r['rows']:>10,} rows  {r['files']:>3} files  {r['mb']:7.2f} MB  {span}")
    elif cmd == "lstm-holdout":
        from nflbet.model import lstm
        lstm.holdout()
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
