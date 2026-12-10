"""Command-line tasks.

    python manage.py refresh [--odds] [--experts]   pull all sources, predict, grade
    python manage.py backfill [SEASON]              build graded history for completed games
    python manage.py grade                          re-grade finished games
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
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv)
