# AnySong: rules for Claude

- Reply in Vietnamese. Local AI music app (ACE-Step 1.5 engine) used by AnyVideo for background music (`AnyVideo/anysong.py`, `music.py`): keep its HTTP API stable or update AnyVideo.
- Run: `run.bat` (first run installs venvs and clones the engine). Parts: `backend/app.py` (FastAPI), `frontend/index.html`, `app_launcher.py` (pywebview window), `gemini_service/` (optional caption/lyrics helper), `engine/ACE-Step-1.5` (third-party: don't edit).
- Needs an NVIDIA GPU (16 GB recommended): don't start generations while another GPU job (ReadAnyBook voice training) runs.
- No test suite. Verify by calling the backend API with a short job (10 s track) in the background; stop the processes you started (`scripts/start.ps1` opens extra windows), never leave them running.
- Edit with the Edit tool or Python (UTF-8).
