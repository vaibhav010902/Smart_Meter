import argparse
import sqlite3
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from xml.dom import minidom
from xml.etree import ElementTree as ET

from gurux_common.enums import TraceLevel
from gurux_dlms.enums import Authentication, InterfaceType
from gurux_dlms.objects import GXDLMSClock, GXDLMSData, GXDLMSRegister
from gurux_net import GXNet
from gurux_net.enums import NetworkType

from GXDLMSSecureClient2 import GXDLMSSecureClient2
from GXDLMSReader import GXDLMSReader


AUTHENTICATIONS = {
    "None": Authentication.NONE,
    "Low": Authentication.LOW,
    "High": Authentication.HIGH,
    "HighMd5": Authentication.HIGH_MD5,
    "HighSha1": Authentication.HIGH_SHA1,
    "HighGMac": Authentication.HIGH_GMAC,
    "HighSha256": Authentication.HIGH_SHA256,
}

NAMEPLATE_FIELDS = [
    ("data", "0.0.96.1.0.255", "G1", "Meter_Serial_Number"),
    ("data", "0.0.96.1.1.255", "G22", "Manufacturer_Name"),
    ("data", "1.0.0.2.0.255", "G17", "Firmware_Version"),
    ("data", "0.0.94.91.9.255", "G15", "Meter_Type"),
    ("data", "1.0.0.4.2.255", "G8", "Internal_CT_Ratio"),
    ("data", "1.0.0.4.3.255", "G7", "Internal_VT_Ratio"),
    ("data", "0.0.96.1.4.255", "", "Meter_Year_of_Manufacture"),
    ("register", "1.0.0.6.0.255", "", "Nominal_Voltage"),
    ("register", "1.0.0.6.3.255", "", "Maximum_Current"),
]

D4_PARAMETERS = [
    ("clock", "0.0.1.0.0.255", "", "Date_Time", "count"),
    ("register", "1.0.14.27.0.255", "P9-1-0-0-0", "Frequency", "Hz"),
    ("register", "1.0.32.27.0.255", "P1-1-4-1-0", "Voltage_VRY", "V"),
    ("register", "1.0.52.27.0.255", "P1-1-5-1-0", "Voltage_VBY", "V"),
    ("register", "1.0.72.27.0.255", "P1-2-3-1-0", "Voltage_VBN", "V"),
    ("register", "1.0.1.29.0.255", "P7-1-0-1-0", "Block_Energy_kWh", "Wh"),
    ("register", "1.0.16.29.0.255", "P7-2-0-0-0", "Net_Active_Energy ", "Wh"),
    ("register", "1.0.2.29.0.255", "P7-1-6-0-0", "Energy_Active_Export", "Wh"),
    ("register", "1.0.5.29.0.255", "P7-2-0-1-0", "Block_Energy_Lag_kvarh", "varh"),
    ("register", "1.0.6.29.0.255", "P7-2-2-0-0", "Energy_kvarh_2Q", "varh"),
    ("register", "1.0.7.29.0.255", "P7-2-3-0-0", "Energy_kvarh_3Q", "varh"),
    ("register", "1.0.8.29.0.255", "P7-2-0-1-0", "Block_Energy_Lead_kvarh", "varh"),
    ("register", "1.0.31.27.0.255", "P2-1-1-1-0", "Current_IR", "A"),
    ("register", "1.0.51.27.0.255", "P2-2-1-1-0", "Current_IY", "A"),
    ("register", "1.0.71.27.0.255", "P2-3-1-1-0", "Current_IB", "A"),
    ("register", "1.0.13.27.0.255", "P4-4-1-0-0", "Power_Factor_PF", "count"),
]

D3_BILLING_FIELDS = [
    ("register", "1.0.1.8.0.255", "P7-1-5-0-0", "Energy_kWh_Import", "Wh"),
    ("register", "1.0.2.8.0.255", "P7-1-6-0-0", "Energy_kWh_Export", "Wh"),
    ("register", "1.0.9.8.0.255", "P7-3-5-0-0", "Energy_kVAh_Import", "VAh"),
    ("register", "1.0.10.8.0.255", "P7-3-6-0-0", "Energy_kVAh_Export", "VAh"),
    ("register", "1.0.5.8.0.255", "P7-2-1-0-0", "Energy_kvarh_1Q", "varh"),
    ("register", "1.0.6.8.0.255", "P7-2-2-0-0", "Energy_kvarh_2Q", "varh"),
    ("register", "1.0.7.8.0.255", "P7-2-3-0-0", "Energy_kvarh_3Q", "varh"),
    ("register", "1.0.8.8.0.255", "P7-2-4-0-0", "Energy_kvarh_4Q", "varh"),
    ("register", "1.0.13.7.0.255", "P4-4-1-0-0", "Power_Factor_PF", "count"),
]


def obis_to_cdf(obis):
    parts = obis.split(".")
    if len(parts) != 6:
        return obis.replace(".", "_")
    return "_".join(f"{int(part):02x}" for part in parts)


def format_value(value):
    if value is None:
        return ""
    if isinstance(value, bytearray):
        try:
            return value.decode("ascii").strip()
        except UnicodeDecodeError:
            return " ".join(f"{b:02X}" for b in value)
    if isinstance(value, bytes):
        try:
            return value.decode("ascii").strip()
        except UnicodeDecodeError:
            return " ".join(f"{b:02X}" for b in value)
    return str(value)


def format_decimal(value):
    try:
        return f"{float(value):.5f}"
    except (TypeError, ValueError):
        return format_value(value)


def format_cdf_datetime(value):
    text = format_value(value)
    for pattern in ("%m/%d/%y %H:%M:%S", "%m/%d/%y %H:%M:%S:%f"):
        try:
            return datetime.strptime(text, pattern).strftime("%Y-%m-%d %H:%M:%S.000")
        except ValueError:
            pass
    return text


def make_client(args):
    client = GXDLMSSecureClient2(True)
    client.interfaceType = InterfaceType.WRAPPER
    client.clientAddress = args.client_address
    client.serverAddress = args.server_address
    client.authentication = AUTHENTICATIONS[args.auth]
    if args.password:
        client.password = args.password
    return client


def read_value(reader, object_kind, logical_name):
    if object_kind == "register":
        obj = GXDLMSRegister(logical_name)
        try:
            reader.read(obj, 3)
        except Exception:
            pass
    elif object_kind == "clock":
        obj = GXDLMSClock(logical_name)
    elif object_kind == "data":
        obj = GXDLMSData(logical_name)
    else:
        raise ValueError(f"Unknown object kind: {object_kind}")
    return reader.read(obj, 2)


def read_meter(args):
    client = make_client(args)
    media = GXNet(NetworkType.TCP, args.host, args.port)
    reader = GXDLMSReader(client, media, TraceLevel.WARNING, None)
    values = {}
    fields = NAMEPLATE_FIELDS + D4_PARAMETERS + D3_BILLING_FIELDS
    try:
        media.open()
        reader.initializeConnection()
        for object_kind, logical_name, *_ in fields:
            if logical_name in values:
                continue
            try:
                values[logical_name] = read_value(reader, object_kind, logical_name)
            except Exception as ex:
                values[logical_name] = None
                print(f"Skipped {logical_name}: {ex}")
    finally:
        reader.close()
    return values


def add_comment(parent, text):
    parent.append(ET.Comment(text))


def build_cdf(args, values):
    now = datetime.now()
    meter_time = values.get("0.0.1.0.0.255")
    cdf_date_time = format_cdf_datetime(meter_time) if meter_time else now.strftime("%Y-%m-%d %H:%M:%S.000")
    cdf_date = cdf_date_time[:10]

    root = ET.Element("CDF")
    utility = ET.SubElement(
        root,
        "UTILITYTYPE",
        {"CODE": args.utility_code, "DATE": cdf_date, "DATA_TYPE": args.data_type},
    )

    general = ET.SubElement(utility, "GENERAL")
    ET.SubElement(
        general,
        "DCU_DETAILS",
        {
            "Name": args.dcu_name,
            "ATTRIBUTE_1": args.attribute_1,
            "ATTRIBUTE_2": args.attribute_2,
            "ATTRIBUTE_3": args.attribute_3,
            "ATTRIBUTE_4": args.attribute_4,
            "ATTRIBUTE_5": args.attribute_5,
            "SERIALNUM": args.dcu_serial,
            "TIME": cdf_date_time[:-4],
        },
    )
    ET.SubElement(general, "METER_DETAILS", {"BAY": args.bay, "IP_ADDRESS": args.host})

    add_comment(utility, "Nameplate Profile")
    d1 = ET.SubElement(utility, "D1")
    for object_kind, logical_name, code, name in NAMEPLATE_FIELDS:
        value = values.get(logical_name)
        if value is None:
            continue
        ET.SubElement(
            d1,
            "NAMEPARAM",
            {
                "CODE": code,
                "OBIS_CODE": obis_to_cdf(logical_name),
                "NAME": name,
                "VALUE": format_value(value),
            },
        )

    add_comment(utility, "Block Profile")
    d4 = ET.SubElement(
        utility,
        "D4",
        {"INTERVALPERIOD": str(args.interval_period), "DEMAND_INTEGRATION_PERIOD": str(args.demand_integration_period)},
    )
    day_profile = ET.SubElement(d4, "DAYPROFILE", {"DATE": cdf_date})
    interval = ET.SubElement(day_profile, "IP", {"INTERVAL": str(args.interval)})
    for object_kind, logical_name, code, name, unit in D4_PARAMETERS:
        value = values.get(logical_name)
        if value is None:
            continue
        if logical_name == "0.0.1.0.0.255":
            cdf_value = cdf_date_time
        else:
            cdf_value = format_decimal(value)
        ET.SubElement(
            interval,
            "PARAMETER",
            {
                "CODE": code,
                "OBIS_CODE": obis_to_cdf(logical_name),
                "NAME": name,
                "VALUE": cdf_value,
                "UNIT": unit,
            },
        )

    add_comment(utility, "Billing Profile")
    d3 = ET.SubElement(utility, "D3")
    billing = ET.SubElement(d3, "BILLING", {"DATE": cdf_date_time})
    for object_kind, logical_name, code, name, unit in D3_BILLING_FIELDS:
        value = values.get(logical_name)
        if value is None:
            continue
        ET.SubElement(
            billing,
            "PROFILE",
            {
                "CODE": code,
                "OBIS_CODE": obis_to_cdf(logical_name),
                "NAME": name,
                "VALUE": format_decimal(value),
                "UNIT": unit,
            },
        )

    add_comment(utility, "Custom Profile")
    ET.SubElement(utility, "D18")
    return root


def write_xml(root, output):
    rough = ET.tostring(root, encoding="utf-8")
    pretty = minidom.parseString(rough).toprettyxml(indent="\t", encoding="utf-8")
    text = pretty.decode("utf-8")
    if text.startswith("<?xml"):
        text = "\n".join(text.splitlines()[1:])
    with open(output, "w", encoding="utf-8") as f:
        f.write(text.strip() + "\n")


def init_outbox(db_file):
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mqtt_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                cdf_file TEXT NOT NULL,
                mqtt_topic TEXT NOT NULL,
                payload TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mqtt_outbox_unsent ON mqtt_outbox(sent_at, id)"
        )


def save_outbox(db_file, cdf_file, topic, payload):
    with sqlite3.connect(db_file) as conn:
        cursor = conn.execute(
            """
            INSERT INTO mqtt_outbox (created_at, cdf_file, mqtt_topic, payload)
            VALUES (?, ?, ?, ?)
            """,
            (datetime.now(timezone.utc).isoformat(), cdf_file, topic, payload),
        )
        return cursor.lastrowid


def get_unsent_rows(db_file, limit):
    with sqlite3.connect(db_file) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            """
            SELECT id, created_at, cdf_file, mqtt_topic, payload
            FROM mqtt_outbox
            WHERE sent_at IS NULL
            ORDER BY id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()


def mark_sent(db_file, record_id):
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE mqtt_outbox SET sent_at = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), record_id),
        )


def create_mqtt_client(args):
    try:
        import paho.mqtt.client as mqtt
    except ImportError as ex:
        raise RuntimeError("Install paho-mqtt to use --mqtt-host.") from ex

    client = mqtt.Client()
    if args.mqtt_username:
        client.username_pw_set(args.mqtt_username, args.mqtt_password)
    if args.mqtt_tls or args.mqtt_ca_cert:
        client.tls_set(
            ca_certs=args.mqtt_ca_cert,
            cert_reqs=ssl.CERT_REQUIRED,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )
    client.connect(args.mqtt_host, args.mqtt_port, 60)
    return client, mqtt


def publish_payload(client, mqtt, topic, payload, qos, retain):
    result = client.publish(topic, payload, qos=qos, retain=retain)
    result.wait_for_publish()
    return result.rc == mqtt.MQTT_ERR_SUCCESS and result.is_published()


def publish_pending(args):
    if not args.mqtt_host:
        return True

    rows = get_unsent_rows(args.sqlite_db, args.sqlite_batch_size)
    if not rows:
        return True

    try:
        client, mqtt = create_mqtt_client(args)
        client.loop_start()
        try:
            for row in rows:
                if not publish_payload(
                    client,
                    mqtt,
                    row["mqtt_topic"],
                    row["payload"],
                    args.mqtt_qos,
                    args.mqtt_retain,
                ):
                    print(f"MQTT publish not confirmed for queued CDF id={row['id']}")
                    return False
                mark_sent(args.sqlite_db, row["id"])
                print(f"MQTT published queued CDF id={row['id']} file={row['cdf_file']}")
        finally:
            client.loop_stop()
            client.disconnect()
        return True
    except Exception as ex:
        print(f"MQTT unavailable. Queued CDF remains in SQLite: {ex}")
        return False


def publish_or_queue(args, cdf_file):
    if not args.mqtt_host:
        return

    with open(cdf_file, "r", encoding="utf-8") as f:
        payload = f.read()

    if not publish_pending(args):
        record_id = save_outbox(args.sqlite_db, cdf_file, args.mqtt_topic, payload)
        print(f"Saved current CDF to SQLite id={record_id} until queued data can replay.")
        return

    try:
        client, mqtt = create_mqtt_client(args)
        client.loop_start()
        try:
            if not publish_payload(
                client, mqtt, args.mqtt_topic, payload, args.mqtt_qos, args.mqtt_retain
            ):
                raise RuntimeError("MQTT publish was not confirmed.")
        finally:
            client.loop_stop()
            client.disconnect()
        print(f"MQTT published current CDF: {args.mqtt_topic}")
    except Exception as ex:
        record_id = save_outbox(args.sqlite_db, cdf_file, args.mqtt_topic, payload)
        print(f"MQTT failed. Saved CDF to SQLite id={record_id}: {ex}")


def parse_args():
    parser = argparse.ArgumentParser(description="Read a DLMS meter and export a CDF XML file.")
    parser.add_argument("--host", default="192.168.56.2")
    parser.add_argument("--port", type=int, default=4059)
    parser.add_argument("--client-address", type=int, default=32)
    parser.add_argument("--server-address", type=int, default=1)
    parser.add_argument("--auth", choices=list(AUTHENTICATIONS.keys()), default="Low")
    parser.add_argument("--password", default="ABCD0001")
    parser.add_argument("--output", default="meter_output.CDF")
    parser.add_argument("--utility-code", default="1")
    parser.add_argument("--data-type", default="CYCLIC")
    parser.add_argument("--dcu-name", default="DLMS-GATEWAY")
    parser.add_argument("--dcu-serial", default="")
    parser.add_argument("--attribute-1", default="")
    parser.add_argument("--attribute-2", default="")
    parser.add_argument("--attribute-3", default="")
    parser.add_argument("--attribute-4", default="")
    parser.add_argument("--attribute-5", default="")
    parser.add_argument("--bay", default="")
    parser.add_argument("--interval-period", type=int, default=15)
    parser.add_argument("--demand-integration-period", type=int, default=15)
    parser.add_argument("--interval", type=int, default=0)
    parser.add_argument(
        "--poll-minutes",
        type=int,
        default=0,
        help="Read repeatedly every N minutes. Use 5 for five-minute D4 snapshots.",
    )
    parser.add_argument(
        "--poll-count",
        type=int,
        default=1,
        help="Number of reads in polling mode. Use 0 to poll forever.",
    )
    parser.add_argument("--mqtt-host", help="MQTT broker host. If set, the generated CDF is published.")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--mqtt-topic", default="meters/dlms/cdf")
    parser.add_argument("--mqtt-username")
    parser.add_argument("--mqtt-password")
    parser.add_argument("--mqtt-qos", type=int, choices=[0, 1, 2], default=1)
    parser.add_argument("--mqtt-retain", action="store_true")
    parser.add_argument("--mqtt-tls", action="store_true")
    parser.add_argument("--mqtt-ca-cert")
    parser.add_argument("--sqlite-db", default="mqtt_outbox.db")
    parser.add_argument("--sqlite-batch-size", type=int, default=100)
    return parser.parse_args()


def output_name_for_poll(output, poll_time):
    path = Path(output)
    timestamp = poll_time.strftime("%Y%m%d_%H%M%S")
    suffix = path.suffix or ".CDF"
    return str(path.with_name(f"{path.stem}_{timestamp}{suffix}"))


def export_once(args, output):
    values = read_meter(args)
    root = build_cdf(args, values)
    write_xml(root, output)
    print(f"CDF written: {output}")
    publish_or_queue(args, output)


def main():
    args = parse_args()
    init_outbox(args.sqlite_db)
    if args.poll_minutes <= 0:
        export_once(args, args.output)
        return

    if args.interval_period == 15:
        args.interval_period = args.poll_minutes
    if args.demand_integration_period == 15:
        args.demand_integration_period = args.poll_minutes

    delay_seconds = args.poll_minutes * 60
    read_number = 0
    while args.poll_count == 0 or read_number < args.poll_count:
        read_number += 1
        poll_time = datetime.now()
        output = output_name_for_poll(args.output, poll_time)
        print(f"Polling read {read_number}: {poll_time:%Y-%m-%d %H:%M:%S}")
        export_once(args, output)
        if args.poll_count != 0 and read_number >= args.poll_count:
            break
        time.sleep(delay_seconds)


if __name__ == "__main__":
    main()
