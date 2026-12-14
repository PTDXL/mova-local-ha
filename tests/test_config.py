import base64
import dataclasses
import json

import pytest

from mova_local.config import ConfigError, load

REQUIRED = {"advertise_host": "203.0.113.10", "tls_cert_file": "/ssl/placeholder/chain.pem",
            "tls_key_file": "/ssl/placeholder/key.pem"}  # PHASE2 D1: optional now, kept as the usual set
OPTIONAL_STRINGS = ["device_id", "device_uid", "mac", "device_ip", "mqtt_host", "mqtt_username",
                    "mqtt_password", "camera_pin", "rt_url", "tx_product_key", "tx_device_name",
                    "tx_device_secret", "advertise_host", "tls_cert_file", "tls_key_file", "hub_passthrough"]


def write(tmp_path, options):
    p = tmp_path / "options.json"
    p.write_text(json.dumps(options))
    return p


def test_defaults_with_only_required(tmp_path):
    cfg = load(write(tmp_path, REQUIRED))
    assert cfg.advertise_host == "203.0.113.10"
    assert cfg.device_model == "mova.vacuum.r2582a"
    assert cfg.region == "eu"
    assert cfg.vendor == "mova" and cfg.manufacturer == "MOVA"
    assert cfg.broker_port == 19974
    assert cfg.api_port == 13267
    assert cfg.upload_http_port == 19980
    assert cfg.web_port == 8099
    assert cfg.mqtt_port == 1883
    assert cfg.hub_gateway_port == 80
    assert cfg.discovery_prefix == "homeassistant"
    assert cfg.discovery_set == "all"
    assert cfg.synthetic_iframe is False
    assert cfg.select_saved_map_before_room_clean is False
    assert cfg.obstacle_photos is True
    assert cfg.log_level == "info"
    assert cfg.device_id == ""
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.region = "us"


def test_r11_all_optional_strings_empty_still_loads(tmp_path):
    cfg = load(write(tmp_path, {**REQUIRED, **{k: "" for k in OPTIONAL_STRINGS}}))
    assert all(getattr(cfg, k) == "" for k in OPTIONAL_STRINGS)


def test_dropped_options_absent(tmp_path):
    cfg = load(write(tmp_path, REQUIRED))
    assert not hasattr(cfg, "upload_https_port")
    assert not hasattr(cfg, "upload_scheme")


def test_d1_first_start_without_options(tmp_path):
    """PHASE2 D1: advertise_host and the TLS files are optional; empty means setup mode (slice W)."""
    cfg = load(write(tmp_path, {}))
    assert (cfg.advertise_host, cfg.tls_cert_file, cfg.tls_key_file) == ("", "", "")


def test_phase2_options_defaults(tmp_path):
    cfg = load(write(tmp_path, REQUIRED))
    assert cfg.integration_api is False  # C3: new users never install the integration
    assert cfg.hub is False and cfg.hub_passthrough == "" and cfg.dns == "off"


def test_phase3_options_defaults(tmp_path):
    assert load(write(tmp_path, REQUIRED)).camera_pin_change is False  # PLAN3 §2: off until T5
    assert load(write(tmp_path, {**REQUIRED, "camera_pin_change": True})).camera_pin_change is True
    assert load(write(tmp_path, REQUIRED)).camera_pin_remove is False  # never run on a robot: off by default
    assert load(write(tmp_path, {**REQUIRED, "camera_pin_remove": True})).camera_pin_remove is True


@pytest.mark.parametrize("value", ["198.51.100.4:8884", "mqtt-addon.local:1", "h:65535"])
def test_hub_passthrough_host_port(tmp_path, value):
    assert load(write(tmp_path, {**REQUIRED, "hub_passthrough": value})).hub_passthrough == value


@pytest.mark.parametrize("value", ["198.51.100.4", ":8884", "h:0", "h:65536", "h:x", "h:88 84", "a b:1",
                                   "http://h:1", "h:1/x"])
def test_hub_passthrough_bad(tmp_path, value):
    with pytest.raises(ConfigError):
        load(write(tmp_path, {**REQUIRED, "hub_passthrough": value}))


@pytest.mark.parametrize("bad", [
    {"broker_port": True}, {"broker_port": "19974"}, {"broker_port": 0}, {"api_port": 70000},
    {"synthetic_iframe": "true"}, {"obstacle_photos": 1},
    {"discovery_set": "everything"}, {"log_level": "trace"}, {"vendor": "xiaomi"}, {"vendor": ""},
    {"device_id": "unknown"}, {"device_id": 1000000001}, {"device_id": "10/1"}, {"device_id": "-"}, {"device_id": "1-2"},
    {"region": "e/u"}, {"device_model": "a+b"}, {"device_uid": "#"},
    {"camera_pin": 1234}, {"device_name": ""}, {"advertise_host": 5},
    {"integration_api": "false"}, {"hub": 1}, {"camera_pin_change": "true"}, {"camera_pin_remove": 1}, {"dns": "yes"}, {"dns": False}, {"hub_passthrough": 5},
    {"hub_gateway_port": 0}, {"hub_gateway_port": "80"},
])
def test_bad_types(tmp_path, bad):
    with pytest.raises(ConfigError):
        load(write(tmp_path, {**REQUIRED, **bad}))


@pytest.mark.parametrize("bad", ["127.0.0.1", "255.255.255.255", "224.0.0.251", "169.254.1.1"])
def test_dns_check_resolver_is_a_server_the_robot_can_ask(tmp_path, bad):
    with pytest.raises(ConfigError, match="dns_check_resolver: must be the address of a DNS server on the LAN"):
        load(write(tmp_path, {**REQUIRED, "dns_check_resolver": bad}))
    assert load(write(tmp_path, {**REQUIRED, "dns_check_resolver": "192.168.1.255"})).dns_check_resolver


@pytest.mark.parametrize("bad", [
    {"bind_host": "0.0.0.0 "}, {"bind_host": "nas.example.test"}, {"bind_host": "::"},
    {"integration_host": "192.0.2.5:19973"}, {"integration_host": "0.0.0.0"},
    {"dns_check_resolver": "adguard.lan"}, {"dns_check_resolver": "0.0.0.0"},
])
def test_bind_and_integration_host_are_ipv4(tmp_path, bad):
    with pytest.raises(ConfigError, match=f"{next(iter(bad))}: must be empty or an IPv4 address"):
        load(write(tmp_path, {**REQUIRED, **bad}))
    cfg = load(write(tmp_path, {**REQUIRED, "bind_host": "0.0.0.0", "integration_host": "192.0.2.5"}))
    assert (cfg.bind_host, cfg.integration_host) == ("0.0.0.0", "192.0.2.5")


def test_not_an_object(tmp_path):
    p = tmp_path / "options.json"
    p.write_text("[]")
    with pytest.raises(ConfigError):
        load(p)


def test_r6_secrets_not_in_repr_or_errors(tmp_path):
    b64_value = base64.b64encode(b"placeholder").decode()
    cfg = load(write(tmp_path, {**REQUIRED, "camera_pin": "PIN-PLACEHOLDER-7391",
                                "mqtt_password": "MQTT-PW-PLACEHOLDER", "tx_device_secret": b64_value}))
    assert cfg.camera_pin == "PIN-PLACEHOLDER-7391"
    text = repr(cfg)
    assert "PIN-PLACEHOLDER-7391" not in text and "MQTT-PW-PLACEHOLDER" not in text and b64_value not in text
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, {**REQUIRED, "camera_pin": ["PIN-PLACEHOLDER-7391"]}))
    assert "PIN-PLACEHOLDER-7391" not in str(e.value)


def test_r11_null_optional_reads_as_empty(tmp_path):
    cfg = load(write(tmp_path, {**REQUIRED, "mqtt_host": None, "camera_pin": None}))
    assert cfg.mqtt_host == "" and cfg.camera_pin == ""


def test_unknown_keys_ignored(tmp_path):
    assert load(write(tmp_path, {**REQUIRED, "future_option": 1})).region == "eu"


def test_negative_device_id(tmp_path):
    assert load(write(tmp_path, {**REQUIRED, "device_id": "-1234567890"})).device_id == "-1234567890"  # issue #1


# ---- extra_robots (several robots on one add-on) -----------------------------------------------------------------

from mova_local.config import _slug, extra_entries, robot_configs  # noqa: E402
from mova_local.discovery import slug  # noqa: E402

UP = {"device_name": "V50 Ultra Complete up", "device_ip": "192.0.2.11"}


def extra(tmp_path, items, **kw):
    return load(write(tmp_path, {**REQUIRED, "device_name": "V50 Ultra Complete down", "device_ip": "192.0.2.10",
                                 "extra_robots": json.dumps(items), **kw}))


def test_extra_robots_default_is_one_robot(tmp_path):
    cfg = load(write(tmp_path, REQUIRED))
    assert cfg.extra_robots == "" and robot_configs(cfg) == [cfg]


def test_extra_robot_gets_its_own_identity_and_the_shared_options(tmp_path):
    cfg = extra(tmp_path, [{**UP, "device_id": "1000000002", "mac": "54:a0:ab:00:00:02"}], region="us", hub=True,
                album_export=True, camera_pin="1234", robot_firmware="4.3.9_4676", photo_export=True,
                tx_product_key="PK", tx_device_name="DN", rt_url="http://127.0.0.1:18080/live.flv")
    first, up = robot_configs(cfg)
    assert first is cfg
    assert (up.device_name, up.device_ip, up.device_id, up.mac) == (UP["device_name"], "192.0.2.11", "1000000002",
                                                                  "54:a0:ab:00:00:02")
    assert (up.region, up.tls_cert_file, up.mqtt_port, up.device_model) == ("us", cfg.tls_cert_file, 1883,
                                                                              cfg.device_model)
    assert up.photo_export and up.photo_export_dir == "/media/mova/photos/v50_ultra_complete_up"
    # what the add-on runs once stays with the first robot
    assert not (up.hub or up.album_export or up.camera_pin or up.robot_firmware or up.rt_url or up.tx_product_key
                or up.extra_robots)


def test_extra_robot_model_can_differ(tmp_path):
    cfg = extra(tmp_path, [{**UP, "device_model": "mova.vacuum.r2525a"}])
    assert robot_configs(cfg)[1].device_model == "mova.vacuum.r2525a"


@pytest.mark.parametrize("text, why", [
    ("not json", "JSON list"), ('{"device_name": "x"}', "JSON list"), ("[1]", "must be an object"),
    ('[{"device_ip": "192.0.2.11"}]', "device_name is required"),
    ('[{"device_name": "Up"}]', "device_ip is required"),
    ('[{"device_name": "Up", "device_ip": "upstairs.lan"}]', "device_ip is required"),
    ('[{"device_name": "Up", "device_ip": "192.0.2.11", "device_id": "abc"}]', "decimal DID"),
    ('[{"device_name": "Up", "device_ip": "192.0.2.11", "device_uid": "a/b"}]', "device_uid must not contain"),
    ('[{"device_name": "Up", "device_ip": "192.0.2.11", "pin": "secret-placeholder"}]', "keys must be among"),
    ('[{"device_name": "Up", "device_ip": 7}]', "must be a string"),
])
def test_extra_robots_refused(tmp_path, text, why):
    with pytest.raises(ConfigError) as e:
        load(write(tmp_path, {**REQUIRED, "extra_robots": text}))
    assert why in str(e.value)
    assert "secret-placeholder" not in str(e.value) and "upstairs.lan" not in str(e.value)  # R6: no values


@pytest.mark.parametrize("items, kw", [
    ([{**UP, "device_name": "V50 ultra complete DOWN"}], {}),  # same entity ids as the first robot
    ([UP, {**UP, "device_name": "Other"}], {}),  # two robots, one address
    ([{**UP, "device_ip": "192.0.2.10"}], {}),  # the first robot's address
    ([{**UP, "device_id": "1000000001"}], {"device_id": "1000000001"}),  # the first robot's DID
    ([{**UP, "device_ip": "::ffff:192.0.2.10"}], {}),  # the first robot's address, IPv4-mapped
])
def test_extra_robots_must_be_apart(tmp_path, items, kw):
    with pytest.raises(ConfigError, match="its own"):
        extra(tmp_path, items, **kw)


def test_extra_robots_need_the_first_robots_address(tmp_path):
    with pytest.raises(ConfigError, match="first robot needs device_ip"):
        extra(tmp_path, [UP], device_ip="")


def test_extra_entries_empty_text():
    assert extra_entries("") == [] and extra_entries("[]") == []


@pytest.mark.parametrize("name", ["MOVA V50 Ultra", "V50 Ultra Complete down", "  Up-stairs #2 ", "ÄÖ robot", ""])
def test_config_slug_is_discovery_slug(name):
    assert _slug(name) == slug(name)
