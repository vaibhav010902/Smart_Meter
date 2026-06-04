import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone

from gurux_common.enums import TraceLevel
from gurux_dlms.GXByteBuffer import GXByteBuffer
from gurux_dlms.enums import Authentication, InterfaceType, ObjectType
from gurux_dlms.objects import GXDLMSData, GXDLMSProfileGeneric, GXDLMSRegister
from gurux_net import GXNet
from gurux_net.enums import NetworkType

from GXDLMSSecureClient2 import GXDLMSSecureClient2
from GXDLMSReader import GXDLMSReader


DEFAULT_COMMON_REGISTERS = (
    "1.0.1.8.0.255",  # Active import energy total (A+)
    "1.0.2.8.0.255",  # Active export energy total (A-)
    "1.0.3.8.0.255",  # Reactive import energy total (R+)
    "1.0.4.8.0.255",  # Reactive export energy total (R-)
    "1.0.1.7.0.255",  # Instantaneous active import power
    "1.0.2.7.0.255",  # Instantaneous active export power
    "1.0.32.7.0.255",  # Voltage L1
    "1.0.31.7.0.255",  # Current L1
)

AUTHENTICATIONS = {
    "None": Authentication.NONE,
    "Low": Authentication.LOW,
    "High": Authentication.HIGH,
    "HighMd5": Authentication.HIGH_MD5,
    "HighSha1": Authentication.HIGH_SHA1,
    "HighGMac": Authentication.HIGH_GMAC,
    "HighSha256": Authentication.HIGH_SHA256,
}


def json_value(value):
    if isinstance(value, bytearray):
        try:
            return value.decode("ascii")
        except UnicodeDecodeError:
            return GXByteBuffer.hex(value)
    if isinstance(value, bytes):
        try:
            return value.decode("ascii")
        except UnicodeDecodeError:
            return GXByteBuffer.hex(bytearray(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [json_value(it) for it in value]
    return value


def make_client(args):
    client = GXDLMSSecureClient2(True)
    client.interfaceType = InterfaceType.WRAPPER
    client.clientAddress = args.client_address
    client.serverAddress = args.server_address
    client.authentication = AUTHENTICATIONS[args.auth]
    if args.password:
        client.password = args.password
    return client


def read_public_association(reader, client):
    reader.getAssociationView()
    rows = []
    for obj in client.objects:
        if isinstance(obj, GXDLMSProfileGeneric):
            continue
        item = {
            "logical_name": str(obj.logicalName),
            "object_type": str(obj.objectType),
            "description": obj.description,
            "attributes": {},
        }
        for index in obj.getAttributeIndexToRead(True):
            if not obj.canRead(index):
                continue
            try:
                item["attributes"][str(index)] = json_value(reader.read(obj, index))
            except Exception as ex:
                item["attributes"][str(index)] = {"error": str(ex)}
        rows.append(item)
    return rows


def try_common_registers(reader, names):
    rows = []
    for logical_name in names:
        register = GXDLMSRegister(logical_name)
        item = {"logical_name": logical_name, "object_type": "REGISTER"}
        try:
            try:
                reader.read(register, 3)
            except Exception:
                pass
            item["value"] = json_value(reader.read(register, 2))
            item["scaler"] = register.scaler
            item["unit"] = str(register.unit)
        except Exception as ex:
            item["error"] = str(ex)
        rows.append(item)
    return rows


def try_data_objects(reader, names):
    rows = []
    for logical_name in names:
        data_object = GXDLMSData(logical_name)
        item = {"logical_name": logical_name, "object_type": "DATA"}
        try:
            item["value"] = json_value(reader.read(data_object, 2))
        except Exception as ex:
            item["error"] = str(ex)
        rows.append(item)
    return rows


def post_json(url, payload):
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.status


def publish_mqtt(host, port, topic, payload):
    try:
        import paho.mqtt.client as mqtt
    except ImportError as ex:
        raise RuntimeError("Install paho-mqtt to use --mqtt-host.") from ex
    client = mqtt.Client()
    client.connect(host, port, 60)
    client.publish(topic, json.dumps(payload), qos=1)
    client.disconnect()


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Read DLMS meter data as JSON.")
    parser.add_argument("--host", default="192.168.56.2")
    parser.add_argument("--port", type=int, default=4059)
    parser.add_argument("--client-address", type=int, default=16)
    parser.add_argument("--server-address", type=int, default=1)
    parser.add_argument(
        "--auth",
        choices=["None", "Low", "High", "HighMd5", "HighSha1", "HighGMac", "HighSha256"],
        default="None",
    )
    parser.add_argument("--password")
    parser.add_argument("--try-common-registers", action="store_true")
    parser.add_argument(
        "--register-obis",
        action="append",
        default=[],
        help="Read an OBIS code as a DLMS Register object. Can be used multiple times.",
    )
    parser.add_argument(
        "--data-obis",
        action="append",
        default=[],
        help="Read an OBIS code as a DLMS Data object. Can be used multiple times.",
    )
    parser.add_argument("--api-url")
    parser.add_argument("--mqtt-host")
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--mqtt-topic", default="meters/dlms/readings")
    parser.add_argument("--output", default="meter_reading.json")
    parser.add_argument(
        "--output-jsonl",
        help="Append each successful reading as one JSON line. Useful for interval polling.",
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=0,
        help="Read continuously every N seconds. Use 60 for one-minute interval.",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=0,
        help="Stop after N readings when --interval-seconds is used. 0 means run forever.",
    )
    return parser.parse_args(argv)


def read_meter(args):
    client = make_client(args)
    media = GXNet(NetworkType.TCP, args.host, args.port)
    reader = GXDLMSReader(client, media, TraceLevel.WARNING, None)
    payload = {
        "read_at": datetime.now(timezone.utc).isoformat(),
        "meter_host": args.host,
        "meter_port": args.port,
        "client_address": args.client_address,
        "server_address": args.server_address,
        "association_objects": [],
    }
    try:
        media.open()
        reader.initializeConnection()
        payload["association_objects"] = read_public_association(reader, client)
        if args.try_common_registers:
            payload["common_register_attempts"] = try_common_registers(
                reader, DEFAULT_COMMON_REGISTERS
            )
        if args.register_obis:
            payload["register_obis_attempts"] = try_common_registers(
                reader, args.register_obis
            )
        if args.data_obis:
            payload["data_obis_attempts"] = try_data_objects(reader, args.data_obis)
    finally:
        reader.close()
    return payload


def write_payload(args, payload):
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=str)
    if args.output_jsonl:
        with open(args.output_jsonl, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, default=str) + "\n")
    print(json.dumps(payload, indent=2, default=str))

    if args.api_url:
        print("API status:", post_json(args.api_url, payload))
    if args.mqtt_host:
        publish_mqtt(args.mqtt_host, args.mqtt_port, args.mqtt_topic, payload)
        print("MQTT published:", args.mqtt_topic)


def run_once(args):
    payload = read_meter(args)
    write_payload(args, payload)


def main(argv):
    args = parse_args(argv)
    if args.interval_seconds <= 0:
        run_once(args)
        return

    reading_count = 0
    while args.count <= 0 or reading_count < args.count:
        started = time.monotonic()
        try:
            run_once(args)
            reading_count += 1
        except KeyboardInterrupt:
            raise
        except Exception as ex:
            print(
                "{} Read failed: {}".format(
                    datetime.now(timezone.utc).isoformat(), ex
                ),
                file=sys.stderr,
            )
        elapsed = time.monotonic() - started
        sleep_time = max(0, args.interval_seconds - elapsed)
        if args.count <= 0 or reading_count < args.count:
            time.sleep(sleep_time)


if __name__ == "__main__":
    main(sys.argv[1:])
