"""Command-line tasks.

    python manage.py refresh [--odds] [--experts]   pull all sources, predict, grade
    python manage.py backfill [SEASON]              build graded history for completed games
    python manage.py grade                          re-grade finished games
    python manage.py train-lstm [SEEDS]             retrain the live LSTM game model (needs torch: pip install torch)
    python manage.py lstm-backtest [--redo]         walk-forward weekly LSTM backtest, 2025-26 (needs torch)
    python manage.py lstm-holdout                   one-off 80/10/10 LSTM study (needs torch)
    python manage.py inplay-backtest [model ...]    in-game prices, network + trees, Monte Carlo policy search, 2026 backtest
                                                    (models: inplay inplay_gbt inplay_rf inplay_tree; default all)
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
    elif cmd == "lstm-holdout":
        from nflbet.model import lstm
        lstm.holdout()
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
