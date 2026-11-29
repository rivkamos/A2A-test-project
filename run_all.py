# =========================
# CONFIG
# =========================
"""
מריץ את שלושת הסוכנים בפקודה אחת (נוח לכיתה).
אפשר גם להריץ כל אחד בטרמינל נפרד, כדי לראות שהם באמת תהליכים נפרדים.

הרצה:  python run_all.py   ואז לפתוח http://127.0.0.1:8000
"""
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
AGENTS: list[str] = ["flight_agent.py", "hotel_agent.py"]
PLANNER: str = "travel_planner.py"


def planner_port() -> str:
    """הפורט נקרא מ-.env (PLANNER_PORT), כמו שהמתכנן עצמו קורא אותו."""
    try:
        from dotenv import load_dotenv

        load_dotenv(HERE / ".env")
    except ImportError:
        pass
    return os.getenv("PLANNER_PORT", "8000")


# =========================
# MAIN
# =========================
def main() -> None:
    processes = [subprocess.Popen([sys.executable, str(HERE / name)]) for name in AGENTS]
    time.sleep(1.5)  # שהכרטיסים יהיו זמינים לפני שהמתכנן מחפש אותם
    processes.append(subprocess.Popen([sys.executable, str(HERE / PLANNER)]))
    print(f"\n🌍 פתחי בדפדפן: http://127.0.0.1:{planner_port()}   (Ctrl+C לעצירה)\n")
    try:
        for process in processes:
            process.wait()
    except KeyboardInterrupt:
        for process in processes:
            process.terminate()


if __name__ == "__main__":
    main()
