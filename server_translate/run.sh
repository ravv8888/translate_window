python3 -m venv ./venv
source venv/bin/activate
 pip install "torch<2.16"
pip install -r requirements.txt
granian --interface asgi app:app
