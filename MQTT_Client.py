import paho.mqtt.client as mqtt
import ssl
import time
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# ── Broker Configuration ──────────────────────────────────────────────────────
BROKER   = "k948ab17.ala.asia-southeast1.emqxsl.com"
PORT     = 8883
USERNAME = "Avery"
PASSWORD = "Avery@12345"
CA_CERT  = "C:/Users/agraw/Downloads/emqx-ca.crt"   # update to your actual path

# ── Topics ────────────────────────────────────────────────────────────────────
PUBLISH_TOPIC   = "avery/data"
SUBSCRIBE_TOPIC = "avery/pub"             # subscribes to all avery/ subtopics
CDF_FILE = Path(__file__).with_name("file.txt")
DB_FILE = Path(__file__).with_name("mqtt_outbox.db")
CONFIG_FILE = Path(__file__).with_name("mqtt_config.json")
PUBLISH_INTERVAL_SECONDS = 5
CONNECT_WAIT_SECONDS = 5

DEFAULT_CONFIG = {
    "broker": BROKER,
    "port": PORT,
    "username": USERNAME,
    "password": PASSWORD,
    "ca_cert": CA_CERT,
    "publish_topic": PUBLISH_TOPIC,
    "subscribe_topic": SUBSCRIBE_TOPIC,
}

# ── Callbacks ─────────────────────────────────────────────────────────────────
def on_connect(client, userdata, flags, reason_code, properties=None):
    if reason_code == 0:
        print(f"[✓] Connected to {BROKER}:{PORT}")
        client.subscribe(SUBSCRIBE_TOPIC, qos=1)
        print(f"[✓] Subscribed to '{SUBSCRIBE_TOPIC}'")
    else:
        print(f"[✗] Connection failed — reason code: {reason_code}")

def on_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    print(f"[!] Disconnected — reason code: {reason_code}")

def on_message(client, userdata, msg):
    payload = msg.payload.decode("utf-8")
    print(f"\n[↓] Received on '{msg.topic}': {payload}")

def on_publish(client, userdata, mid, reason_code=None, properties=None):
    print(f"[↑] Message published (mid={mid})")

# ── Client Setup ──────────────────────────────────────────────────────────────
def load_config():
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        config = json.load(f)
    return {**DEFAULT_CONFIG, **config}

def apply_config(config):
    global BROKER, PORT, USERNAME, PASSWORD, CA_CERT, PUBLISH_TOPIC, SUBSCRIBE_TOPIC
    BROKER = config["broker"]
    PORT = int(config["port"])
    USERNAME = config["username"]
    PASSWORD = config["password"]
    CA_CERT = config["ca_cert"]
    PUBLISH_TOPIC = config["publish_topic"]
    SUBSCRIBE_TOPIC = config["subscribe_topic"]

def config_signature(config):
    return json.dumps(config, sort_keys=True)

def init_db():
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mqtt_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                cdf_file TEXT NOT NULL,
                cdf_content TEXT NOT NULL,
                payload TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mqtt_outbox_unsent ON mqtt_outbox(sent_at, created_at)"
        )

def build_payload(counter: int, created_at: str, cdf_content: str) -> str:
    return json.dumps(
        {
            "counter": counter,
            "created_at": created_at,
            "cdf_file": CDF_FILE.name,
            "cdf_content": cdf_content,
        }
    )

def save_current_reading(counter: int):
    created_at = datetime.now(timezone.utc).isoformat()
    cdf_content = CDF_FILE.read_text(encoding="utf-8")
    payload = build_payload(counter, created_at, cdf_content)
    with sqlite3.connect(DB_FILE) as conn:
        cursor = conn.execute(
            """
            INSERT INTO mqtt_outbox (created_at, cdf_file, cdf_content, payload)
            VALUES (?, ?, ?, ?)
            """,
            (created_at, CDF_FILE.name, cdf_content, payload),
        )
        record_id = cursor.lastrowid
    print(f"[DB] Saved Reading.CDF snapshot id={record_id} at {created_at}")
    return record_id

def get_unsent_rows(limit=100):
    with sqlite3.connect(DB_FILE) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            """
            SELECT id, created_at, payload
            FROM mqtt_outbox
            WHERE sent_at IS NULL
            ORDER BY created_at ASC, id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

def get_unsent_count():
    with sqlite3.connect(DB_FILE) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM mqtt_outbox WHERE sent_at IS NULL"
        ).fetchone()[0]

def mark_sent(record_id: int):
    sent_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute(
            "UPDATE mqtt_outbox SET sent_at = ? WHERE id = ?",
            (sent_at, record_id),
        )

def connect_if_needed(client: mqtt.Client, has_connected: bool) -> bool:
    if client.is_connected():
        return has_connected
    try:
        if has_connected:
            print("[...] Reconnecting to MQTT broker ...")
            client.reconnect()
        else:
            print(f"[...] Connecting to {BROKER}:{PORT} ...")
            client.connect(BROKER, PORT, keepalive=60)
        deadline = time.time() + CONNECT_WAIT_SECONDS
        while time.time() < deadline:
            if client.is_connected():
                return True
            time.sleep(0.2)
        return True
    except Exception as ex:
        print(f"[!] MQTT connection unavailable: {ex}")
        return has_connected

def publish_pending(client: mqtt.Client):
    if not client.is_connected():
        print(f"[MQTT] Offline. Pending snapshots: {get_unsent_count()}")
        return
    pending_count = get_unsent_count()
    if pending_count:
        print(f"[MQTT] Sending {pending_count} pending snapshot(s) in timestamp order")
    for row in get_unsent_rows():
        try:
            result = client.publish(PUBLISH_TOPIC, row["payload"], qos=1)
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                print(f"[!] Publish failed for id={row['id']} rc={result.rc}")
                break
            result.wait_for_publish(timeout=10)
        except Exception as ex:
            print(f"[!] Publish error for id={row['id']}: {ex}")
            break
        if not result.is_published():
            print(f"[!] Publish not confirmed for id={row['id']}; keeping it pending")
            break
        mark_sent(row["id"])
        print(f"[MQTT] Published stored snapshot id={row['id']} created_at={row['created_at']}")

def create_client() -> mqtt.Client:
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="avery-python-client",
        clean_session=True,
    )

    # Credentials
    client.username_pw_set(USERNAME, PASSWORD)

    # TLS — server verification with the provided CA certificate
    client.tls_set(
        ca_certs=CA_CERT,
        certfile=None,          # no client certificate needed
        keyfile=None,
        cert_reqs=ssl.CERT_REQUIRED,
        tls_version=ssl.PROTOCOL_TLS_CLIENT,
    )

    # Attach callbacks
    client.on_connect    = on_connect
    client.on_disconnect = on_disconnect
    client.on_message    = on_message
    client.on_publish    = on_publish

    return client

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    init_db()
    config = load_config()
    apply_config(config)
    active_signature = config_signature(config)
    client = create_client()

    print(f"[…] Connecting to {BROKER}:{PORT} …")
    has_connected = connect_if_needed(client, False)

    # Start network loop in a background thread
    client.loop_start()

    # Give the connection a moment to establish if the broker is reachable.
    time.sleep(2)

    try:
        counter = 0
        while True:
            try:
                latest_config = load_config()
                latest_signature = config_signature(latest_config)
                if latest_signature != active_signature:
                    print("[CONFIG] MQTT config changed. Reconnecting with new settings ...")
                    client.loop_stop()
                    client.disconnect()
                    apply_config(latest_config)
                    active_signature = latest_signature
                    client = create_client()
                    client.loop_start()
                    has_connected = False
            except Exception as ex:
                print(f"[!] Failed to reload MQTT config: {ex}")

            try:
                save_current_reading(counter)
            except Exception as ex:
                print(f"[!] Failed to save Reading.CDF: {ex}")

            has_connected = connect_if_needed(client, has_connected)
            publish_pending(client)

            counter += 1
            time.sleep(PUBLISH_INTERVAL_SECONDS)

    except KeyboardInterrupt:
        print("\n[!] Interrupted — disconnecting …")

    finally:
        client.loop_stop()
        client.disconnect()
        print("[✓] Disconnected cleanly.")

if __name__ == "__main__":
    main()
