"""store_total_size key-space budget tests (basic check + pipeline budget)."""
import inspect
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import benchmark as bm


def test_store_total_bytes_parsing():
    assert bm._store_total_bytes({}) is None
    assert bm._store_total_bytes({"store_total_size": ""}) is None
    assert bm._store_total_bytes({"store_total_size": 0}) is None
    assert bm._store_total_bytes({"store_total_size": "20GB"}) == 20 * 1024 ** 3
    assert bm._store_total_bytes({"store_total_size": 1073741824}) == 1024 ** 3


def test_basic_store_check():
    # unset store -> no-op
    bm._basic_store_check({}, {"data_size": ["8MB"], "key_count": 100000})
    # fits
    bm._basic_store_check({"store_total_size": "1GB"},
                          {"data_size": ["8MB"], "key_count": 100})
    # exceeds (100 x 8MB = 800MB >= 512MB)
    try:
        bm._basic_store_check({"store_total_size": "500MB"},
                              {"data_size": ["8MB"], "key_count": 100})
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "store_total_size" in str(exc) and "800" in str(exc)
    # one bad size in the sweep fails the whole config
    try:
        bm._basic_store_check({"store_total_size": "1GB"},
                              {"data_size": ["64KB", "8MB"], "key_count": 1000})
        raise AssertionError("should raise")
    except RuntimeError:
        pass


def test_pipeline_key_budget_requires_store():
    """No store source -> HARD error (pipeline sizes its write space purely
    from the store capacity; an unbounded run exhausts the store)."""
    try:
        bm._pipeline_key_budget({}, 4, 8 << 20, 1, "8MB")
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "store_total_size" in str(exc)
        assert "master_metrics" in str(exc)


def test_pipeline_key_budget_formula():
    # 20GB store, 4 writers, 8MB data: int(20GiB*0.9) // (8MiB*4) = 576
    assert bm._pipeline_key_budget({"store_total_size": "20GB"},
                                   4, 8 << 20, 1, "8MB") == 576
    # probed (B) alone works the same way
    assert bm._pipeline_key_budget({"_store_total_auto": 20 * 1024 ** 3},
                                   4, 8 << 20, 1, "8MB") == 576
    # 20GB / 32 writers / 8MB = 72 (the 16-node rank_smoke shape)
    assert bm._pipeline_key_budget({"store_total_size": "20GB"},
                                   32, 8 << 20, 1, "8MB") == 72
    # min rule: A=20GB + B=100GB -> cap from 20GB
    assert bm._pipeline_key_budget(
        {"store_total_size": "20GB", "_store_total_auto": 100 * 1024 ** 3},
        4, 8 << 20, 1, "8MB") == 576
    # min rule: A=100GB + B=20GB -> cap from B (20GB)
    assert bm._pipeline_key_budget(
        {"store_total_size": "100GB", "_store_total_auto": 20 * 1024 ** 3},
        4, 8 << 20, 1, "8MB") == 576
    # min rule: A=10GB + B=20GB -> cap from 10GB (part of the cluster)
    assert bm._pipeline_key_budget(
        {"store_total_size": "10GB", "_store_total_auto": 20 * 1024 ** 3},
        4, 8 << 20, 1, "8MB") == 288


def test_pipeline_key_budget_too_small():
    try:
        bm._pipeline_key_budget({"store_total_size": "32MB"},
                                4, 8 << 20, 1, "8MB")
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "too small" in str(exc)


def test_parse_prometheus_metrics():
    text = """# HELP segment_total_capacity_bytes total
# TYPE segment_total_capacity_bytes gauge
segment_total_capacity_bytes 2.147483648e+10
segment_allocated_bytes{pool="a"} 1073741824
master_total_capacity_bytes 21474836480
"""
    v = bm._parse_prometheus_metrics(text)
    assert v["segment_total_capacity_bytes"] == [21474836480.0]
    assert v["segment_allocated_bytes"] == [1073741824.0]  # labels stripped
    assert "HELP" not in v


def test_parse_labeled_series_summed():
    """Real-cluster shape: a LABELED family (per-segment) must keep every
    series and aggregate by SUM — a per-name dedup parsed it to the last
    series (0) and lost the capacity entirely."""
    text = """master_allocated_bytes 0
master_total_capacity_bytes 193273528320
segment_allocated_bytes{segment="a:1"} 0
segment_allocated_bytes{segment="b:2"} 0
segment_total_capacity_bytes{segment="a:1"} 12884901888
segment_total_capacity_bytes{segment="b:2"} 12884901888
segment_total_capacity_bytes{segment="c:3"} 0
segment_total_capacity_bytes{segment="d:4"} 0
mooncake_vsegment_logical_capacity_bytes 0
mooncake_vsegment_logical_free_bytes 0
"""
    v = bm._parse_prometheus_metrics(text)
    assert len(v["segment_total_capacity_bytes"]) == 4
    assert bm._metric_total(v, "segment_total_capacity_bytes") == \
        2 * 12884901888
    assert bm._metric_total(v, "master_total_capacity_bytes") == 193273528320
    assert bm._metric_total(v, "segment_allocated_bytes") == 0
    assert bm._metric_total(v, "missing_metric") is None


def test_master_metrics_url_is_explicit_only():
    """ONLY global.json master_metrics_url is used: no derivation from
    master_addr, no baked-in port default."""
    assert bm._master_metrics_url({}) == ""
    assert bm._master_metrics_url({"master_addr": "10.0.0.7:50051"}) == ""
    assert bm._master_metrics_url(
        {"master_addr": "10.0.0.7:50051", "master_metrics_port": 19000}) == ""
    assert bm._master_metrics_url(
        {"master_addr": "10.0.0.7:50051",
         "master_metrics_url": "http://m:19000/metrics"}) == \
        "http://m:19000/metrics"


def test_store_capacity_resolution_min_rule():
    """A=configured, B=probed: effective = min(A, B); single source stands;
    neither -> None. Source labels drive the startup log line."""
    # A only
    a, b, eff, src = bm._store_capacity_resolution({"store_total_size": "5GB"})
    assert (a, b, eff, src) == (5 * 1024 ** 3, None, 5 * 1024 ** 3,
                                "configured")
    # B only
    a, b, eff, src = bm._store_capacity_resolution(
        {"_store_total_auto": 20 * 1024 ** 3})
    assert (a, b, eff, src) == (None, 20 * 1024 ** 3, 20 * 1024 ** 3, "probed")
    # both: A < B -> A   ("use part of the cluster")
    a, b, eff, src = bm._store_capacity_resolution(
        {"store_total_size": "5GB", "_store_total_auto": 20 * 1024 ** 3})
    assert eff == 5 * 1024 ** 3 and src == "min(configured,probed)"
    # both: A > B -> B   ("use the whole cluster capacity, capped by reality")
    a, b, eff, src = bm._store_capacity_resolution(
        {"store_total_size": "50GB", "_store_total_auto": 20 * 1024 ** 3})
    assert eff == 20 * 1024 ** 3 and src == "min(configured,probed)"
    # neither
    assert bm._store_capacity_resolution({}) == (None, None, None, "none")
    assert bm._store_total_bytes({}) is None


def test_discover_store_capacity_auto(monkeypatch):
    text = ("segment_total_capacity_bytes 21474836480\n"
            "segment_allocated_bytes 1073741824\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text)
    g = {"master_metrics_url": "http://10.0.0.7:19000/metrics"}
    total = bm.discover_store_capacity(None, g)
    assert total == 21474836480
    assert g["_store_total_auto"] == 21474836480
    # budget now uses the probed value
    assert bm._pipeline_key_budget(g, 4, 8 << 20, 1, "8MB") == 576
    # small configured budget caps the probed capacity (min rule)
    g["store_total_size"] = "1GB"
    assert bm._store_total_bytes(g) == 1024 ** 3


def test_nof_v3_budget_uses_published_vsegment_capacity(monkeypatch):
    total = 32 << 40
    text = ("master_total_capacity_bytes 1073741824\n"
            "master_total_nof_capacity_bytes 87960930222080\n"
            "mooncake_vsegment_formed_capacity_bytes 1099511627776\n"
            "mooncake_vsegment_allocated_bytes 4096\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url: text)
    for role in ("rank", "recall"):
        path = os.path.join(bm.CONFIGS_DIR, "_k8s", "global.nof-" + role + ".json")
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        assert bm._master_metrics_url(cfg).endswith(":17702/metrics")
        assert bm.discover_store_capacity(None, cfg) is None
        assert bm._store_total_bytes(cfg) is None
    text += "mooncake_vsegment_total_capacity_bytes {}\n".format(total)
    assert bm.discover_store_capacity(None, cfg) == total
    assert bm._store_total_bytes(cfg) == total
    snap = bm._store_usage_snapshot(None, cfg)
    assert (snap["total"], snap["allocated"]) == (total, 4096)
    plan = {"writer_threads": 4}
    for copies in (1, 2):
        kv = {"kvtest": {"replica_num": copies}}
        expected = int(total * 0.9) // (4 * copies * (8 << 20))
        assert bm._kvtest_key_pool(kv, cfg, plan, 4, 8 << 20, "8MB") == expected // 4 * 4


def test_capacity_probe_waits_for_cold_quota(monkeypatch):
    cfg = {"store_capacity_source": "vsegment", "master_metrics_url": "http://m:1/metrics"}
    gauge = "mooncake_vsegment_total_capacity_bytes "
    monkeypatch.setattr(bm, "_http_get_text", lambda url: gauge + "0")
    monkeypatch.setattr(bm.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(bm, "_fetch_master_metrics_text", lambda *args: (gauge + "4096", "test"))
    assert bm.discover_store_capacity(None, cfg, wait_for_quota=True) == 4096


def test_discover_store_capacity_failure_is_warn_only(monkeypatch, capsys):
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: None)
    g = {"master_metrics_url": "http://10.0.0.7:19000/metrics"}
    assert bm.discover_store_capacity(None, g) is None
    assert "_store_total_auto" not in g
    assert "store capacity probe failed" in capsys.readouterr().out
    # unset -> infinite behaviour preserved
    assert bm._store_total_bytes(g) is None


def test_discover_skip_is_explicit_warn(monkeypatch, capsys):
    """No metrics source configured -> loud WARN (a silent skip hid a real
    store-exhaustion incident)."""
    g = {}   # no master_addr / master_metrics_url / store_total_size
    assert bm.discover_store_capacity(None, g) is None
    out = capsys.readouterr().out
    assert "store capacity probe failed" in out and "will FAIL" in out


def test_discover_labeled_metrics_sums(monkeypatch):
    text = ("master_total_capacity_bytes 193273528320\n"
            "segment_total_capacity_bytes{segment=\"a\"} 12884901888\n"
            "segment_total_capacity_bytes{segment=\"b\"} 12884901888\n"
            "segment_allocated_bytes{segment=\"a\"} 0\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text)
    g = {"master_metrics_url": "http://10.0.0.7:19000/metrics"}
    assert bm.discover_store_capacity(None, g) == 193273528320
    assert g["_store_total_auto"] == 193273528320
    # segment fallback/preference: master_total wins above; without it the
    # labeled series are summed
    text2 = ("segment_total_capacity_bytes{segment=\"a\"} 12884901888\n"
             "segment_total_capacity_bytes{segment=\"b\"} 12884901888\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text2)
    g2 = {"master_metrics_url": "http://10.0.0.7:19000/metrics"}
    assert bm.discover_store_capacity(None, g2) == 2 * 12884901888


def test_probe_metrics_via_exec_needs_svc_url(monkeypatch):
    """The exec fallback derives svc/ns/port from master_metrics_url; a URL
    without a port or without a svc DNS host cannot drive it (and there is
    no default to fall back to)."""
    cluster = {"_controller": {"ip": "1.2.3.4"}, "k8s": {}}
    calls = []
    monkeypatch.setattr(bm, "controller_run",
                        lambda *a, **k: (calls.append(a), ("", 0))[1])
    got, why = bm._probe_metrics_via_exec(
        cluster, "http://mooncake-master.mooncake.svc.cluster.local/metrics")
    assert got is None and "must include the metrics port" in why
    assert not calls
    got, why = bm._probe_metrics_via_exec(
        cluster, "http://10.0.0.7:19000/metrics")
    assert got is None and "svc DNS form" in why
    assert not calls


def test_probe_metrics_via_exec(monkeypatch):
    """URL -> endpoints targetRef -> pod name -> kubectl exec curl."""
    text = "master_total_capacity_bytes 193273528320\n"
    calls = []

    def fake_run(controller, args, check=True, timeout=None):
        calls.append(list(args))
        a = " ".join(str(x) for x in args)
        if "get" in a and "endpoints" in a:
            return "mooncake-master-657f88fc6c-vfp4f", 0
        if " exec " in a:
            return text, 0
        return "", 0

    monkeypatch.setattr(bm, "controller_run", fake_run)
    cluster = {"_controller": {"ip": "1.2.3.4"}, "k8s": {}}
    url = "http://mooncake-master.mooncake.svc.cluster.local:17702/metrics"
    got, src = bm._probe_metrics_via_exec(cluster, url)
    assert got == text
    assert src == ("kubectl exec mooncake/mooncake-master-657f88fc6c-vfp4f:17702")
    # endpoints lookup uses the svc/ns parsed from the URL
    ep_argv = " ".join(str(x) for x in calls[0])
    assert "-n mooncake get endpoints mooncake-master" in ep_argv
    assert "jsonpath=" in ep_argv and "targetRef.name" in ep_argv
    # exec targets localhost:<url port> inside the pod
    exec_args = [c for c in calls if " exec " in " ".join(str(x) for x in c)]
    assert exec_args and "http://localhost:17702/metrics" in " ".join(
        str(x) for x in exec_args[0])
    # no endpoints targetRef -> None + reason
    monkeypatch.setattr(bm, "controller_run",
                        lambda *a, **k: ("", 0))
    got, why = bm._probe_metrics_via_exec(cluster, url)
    assert got is None and "backing pod" in why
    # exec curl failure -> None + reason
    def failing_exec(controller, args, check=True, timeout=None):
        a = " ".join(str(x) for x in args)
        if "endpoints" in a:
            return "mooncake-master-x", 0
        return "000", 1
    monkeypatch.setattr(bm, "controller_run", failing_exec)
    got, why = bm._probe_metrics_via_exec(cluster, url)
    assert got is None and "curl failed" in why


def test_no_hardcoded_metrics_defaults():
    """Regression guard for the hard rule: the code must not bake in a
    host/port/namespace/pod default for the master metrics probe."""
    src = "\n".join(inspect.getsource(fn) for fn in (
        bm._master_metrics_url, bm._probe_metrics_via_exec,
        bm.discover_store_capacity, bm._fetch_master_metrics_text))
    assert "17702" not in src
    assert "mooncake-master" not in src
    for key in ("master_metrics_port", "master_metrics_namespace",
                "master_metrics_pod"):
        assert 'get("{}"'.format(key) not in src


def test_pipeline_key_space_ratio_configurable():
    """pipeline.key_space_ratio overrides the built-in 0.9 headroom."""
    assert bm._pipeline_key_space_ratio({}) == 0.9
    assert bm._pipeline_key_space_ratio({"pipeline": {}}) == 0.9
    assert bm._pipeline_key_space_ratio(
        {"pipeline": {"key_space_ratio": 0.8}}) == 0.8
    # smaller ratio -> smaller cap (20GiB*0.8 // (8MiB*4) = 512)
    assert bm._pipeline_key_budget(
        {"store_total_size": "20GB", "pipeline": {"key_space_ratio": 0.8}},
        4, 8 << 20, 1, "8MB") == 512
    # default unchanged
    assert bm._pipeline_key_budget({"store_total_size": "20GB"},
                                   4, 8 << 20, 1, "8MB") == 576


def test_pipeline_key_space_ratio_rejects_bad_values():
    for bad in (0, 1, 1.5, -0.1, "abc"):
        try:
            bm._pipeline_key_space_ratio({"pipeline": {"key_space_ratio": bad}})
            raise AssertionError("should raise for {!r}".format(bad))
        except RuntimeError as exc:
            assert "key_space_ratio" in str(exc)


def test_store_usage_snapshot_parses_per_segment(monkeypatch):
    text = ("master_total_capacity_bytes 1000000000\n"
            "segment_allocated_bytes{segment=\"a\"} 5000\n"
            "segment_allocated_bytes{segment=\"b\"} 0\n"
            "segment_total_capacity_bytes{segment=\"a\"} 600000000\n"
            "segment_total_capacity_bytes{segment=\"b\"} 400000000\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text)
    snap = bm._store_usage_snapshot(
        None, {"master_metrics_url": "http://m:1/metrics"})
    assert snap["allocated"] == 5000
    assert snap["total"] == 1000000000
    assert snap["seg_alloc"] == [5000.0, 0.0]
    assert snap["seg_cap"] == [600000000.0, 400000000.0]
    # no url -> unavailable
    assert bm._store_usage_snapshot(None, {}) is None


def test_verify_store_clean_warn_by_default(monkeypatch, capsys):
    text = ("master_total_capacity_bytes 1000000\n"
            "segment_allocated_bytes{segment=\"a\"} 50000\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text)
    snap = bm._verify_store_clean(
        None, {"master_metrics_url": "http://m:1/metrics"}, "cfg", "start")
    assert snap is not None
    out = capsys.readouterr().out
    assert "not fully empty" in out and "[WARN]" in out


def test_verify_store_clean_fails_when_required(monkeypatch):
    text = "master_total_capacity_bytes 1000000\n" \
           "segment_allocated_bytes{segment=\"a\"} 50000\n"
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text)
    try:
        bm._verify_store_clean(
            None, {"master_metrics_url": "http://m:1/metrics",
                   "pipeline": {"require_clean_store": True}}, "cfg", "start")
        raise AssertionError("should raise")
    except RuntimeError as exc:
        assert "NOT clean" in str(exc)


def test_verify_store_clean_ok_when_empty(monkeypatch, capsys):
    text = ("master_total_capacity_bytes 1000000\n"
            "segment_allocated_bytes{segment=\"a\"} 0\n")
    monkeypatch.setattr(bm, "_http_get_text", lambda url, timeout=5: text)
    bm._verify_store_clean(
        None, {"master_metrics_url": "http://m:1/metrics"}, "cfg", "start")
    out = capsys.readouterr().out
    assert "store after remove allocated=" in out
    assert "not fully empty" not in out

