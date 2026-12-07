import websocket
import json
import os
from dotenv import load_dotenv
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / "finnhub.env")

API_KEY = os.environ["FINNHUB_API_KEY"]

def on_open(ws):
    ws.send(json.dumps({
        "type": "subscribe",
        "symbol": "AAPL"
    }))
    print("Subscription sent")

def on_message(ws, message):
    print("RAW RESPONSE:", message)

def on_error(ws, error):
    print("ERROR:", error)

def on_close(ws, close_status_code, close_msg):
    print("CLOSE CODE:", close_status_code)
    print("CLOSE REASON:", close_msg)

websocket.enableTrace(True)
ws = websocket.WebSocketApp(
    f"wss://ws.finnhub.io?token={API_KEY}",
    on_open=on_open,
    on_message=on_message,
    on_error=on_error
)

ws.run_forever()