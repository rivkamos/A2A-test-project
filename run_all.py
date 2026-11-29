# =========================
# CONFIG
# =========================
"""
מריץ את שלושת הסוכנים בפקודה אחת (נוח לכיתה).
אפשר גם להריץ כל אחד בטרמינל נפרד, כדי לראות שהם באמת תהליכים נפרדים.

הרצה:  python run_all.py   ואז לפתוח http://127.0.0.1:8000
"""
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
AGENTS: list[str] = ["flight_agent.py", "hotel_agent.py"]
PLANNER: str = "travel_planner.py"


# =========================
# MAIN
# =========================
def main() -> None:
    processes = [subprocess.Popen([sys.executable, str(HERE / name)]) for name in AGENTS]
    time.sleep(1.5)  # שהכרטיסים יהיו זמינים לפני שהמתכנן מחפש אותם
    processes.append(subprocess.Popen([sys.executable, str(HERE / PLANNER)]))
    print("\n🌍 פתחי בדפדפן: http://127.0.0.1:8000   (Ctrl+C לעצירה)\n")
    try:
        for process in processes:
            process.wait()
    except KeyboardInterrupt:
        for process in processes:
            process.terminate()


if __name__ == "__main__":
    main()
