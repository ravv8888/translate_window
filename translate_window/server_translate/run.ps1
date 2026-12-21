$ErrorActionPreference = "Stop"

python -m venv .\venv
.\venv\Scripts\Activate.ps1
pip install "torch<2.16"
pip install -r requirements.txt
granian --interface asgi app:app
