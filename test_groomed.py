import importlib.util, json, os, sys, tempfile, types
sys.modules.setdefault("requests", types.ModuleType("requests"))
_bs4 = types.ModuleType("bs4"); _bs4.BeautifulSoup = object; sys.modules.setdefault("bs4", _bs4)
spec = importlib.util.spec_from_file_location("sb", os.path.join(os.path.dirname(__file__), "snowbasin_watch.py"))
sb = importlib.util.module_from_spec(spec); spec.loader.exec_module(sb)

lines = [
 # Trail Key legend: bare Groomed must NOT attach to anything
 "Trail Key", "Toggle accordion", "Open", "Closed", "Groomed", "Snowmaking in Effect",
 "Needles", "Toggle accordion", "Trail Name", "Status",
 "Bear Hollow", "Trail Open", "Groomed",
 "Bear Hollow Woods", "Trail Open",          # trail after a groomed one: was invisible
 "Needles Way", "Trail Open", "Groomed",
 "Penny Lane", "Trail Closed",
 "Porcupine", "Toggle accordion", "Trail Name", "Status",
 "Middle Bowl Traverse", "Trail Open", "Groomed",
 "Porky Face", "Trail Open",
]
lifts, trails, gates, groomed = sb.parse_report(lines)
assert groomed == ["Needles :: Bear Hollow", "Needles :: Needles Way", "Porcupine :: Middle Bowl Traverse"], groomed
assert "Needles :: Bear Hollow Woods" in trails and "Porcupine :: Porky Face" in trails, trails
assert not any(k.endswith(":: Groomed") for k in trails), trails
assert sb.build_groomed_text(groomed) == "Groomed (3): Bear Hollow, Needles Way, Middle Bowl Traverse"
# icon glyph form
assert sb.normalize_text("\ue911 Groomed") == "Groomed"
print("parser tests pass:", groomed)

# Migration: old state (no groomed key, bogus entries) -> silent pass, no telegram
with tempfile.TemporaryDirectory() as d:
    os.chdir(d)
    sb.STATE_FILE = os.path.join(d, "state.json"); sb.BOT_CONFIG_FILE = os.path.join(d, "cfg.json")
    json.dump({"lifts": {}, "trails": {"Needles :: Groomed": "Trail Open"}, "gates": {}}, open(sb.STATE_FILE, "w"))
    json.dump({"interval_minutes": 5, "last_checked": None, "last_update_id": 0}, open(sb.BOT_CONFIG_FILE, "w"))
    sent = []; sb.telegram_notify = lambda t, chat_ids=None: sent.append(t)
    sb.process_telegram_commands = lambda cfg: cfg
    sb.fetch_lines = lambda: (lines, "<html></html>")
    from datetime import datetime
    def at(day, hour, minute=0):
        return datetime(2026, 12, day, hour, minute, tzinfo=sb.MOUNTAIN_TZ).timestamp()
    def run(now, fetch):
        cfg = json.load(open(sb.BOT_CONFIG_FILE)); cfg["last_checked"] = None
        json.dump(cfg, open(sb.BOT_CONFIG_FILE, "w"))
        sb.time = types.SimpleNamespace(time=lambda: now)
        sb.fetch_lines = lambda: (fetch, "<html></html>")
        sb.main()
    run(at(18, 21), lines)  # migration on the evening of Dec 18
    assert sent == [], sent
    state = json.load(open(sb.STATE_FILE)); assert state["groomed"] == groomed, state
    print("migration pass silent, state upgraded")
    # Dec 19 morning: groomed set changes (Porky Face added). Held until the
    # set is stable 30 min, then one full-list alert.
    lines2 = [l for l in lines]
    i = lines2.index("Porky Face"); lines2.insert(i + 2, "Groomed")
    run(at(19, 6, 5), lines2); assert sent == [], sent  # just changed, not stable
    run(at(19, 6, 20), lines2); assert sent == [], sent  # 15 min stable, still held
    run(at(19, 6, 40), lines2)
    assert sent == ["Groomed (4): Bear Hollow, Needles Way, Middle Bowl Traverse, Porky Face"], sent
    run(at(19, 7, 0), lines2); assert len(sent) == 1, sent  # unchanged, no repeat
    # A second change the same morning is capped: no second groomed alert Dec 19,
    # but it is held and goes out the next morning.
    lines3 = [l for l in lines2]
    i = lines3.index("Penny Lane"); lines3[i + 1] = "Trail Open"; lines3.insert(i + 2, "Groomed")
    # Penny Lane opening is an open alert (immediate); groomed part must be held.
    run(at(19, 7, 10), lines3); assert sent[-1] == "Open: Penny Lane", sent
    run(at(19, 8, 0), lines3); assert len(sent) == 2, sent  # capped for Dec 19
    run(at(20, 6, 5), lines3)
    assert sent[-1] == "Groomed (5): Bear Hollow, Needles Way, Penny Lane, Middle Bowl Traverse, Porky Face", sent
    # Evening change waits for the next morning window.
    lines4 = [l for l in lines]  # back to the original 3 groomed
    run(at(20, 20, 0), lines4); assert len(sent) == 3, sent
    run(at(21, 6, 5), lines4)
    assert sent[-1] == "Groomed (3): Bear Hollow, Needles Way, Middle Bowl Traverse", sent
    print("once-each-morning cap: stable hold, same-morning cap, next-morning delivery all pass")
print("ALL PASS")
