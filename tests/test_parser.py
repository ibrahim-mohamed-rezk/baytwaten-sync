"""Run: python -m tests.test_parser"""
import re
from pathlib import Path

from app.console import utf8_console
from app.dashboard import match
from app.parser import normalize, parse_reservation, plot_key

utf8_console()

PREFIX = re.compile(r"^\[[^\]]+\] [^:]+: ", re.M)


def messages():
    text = (Path(__file__).parent / "sample_messages.txt").read_text(encoding="utf-8")
    return [m.strip() for m in PREFIX.split(text) if m.strip()]


def test_parse():
    msgs = messages()
    parsed = [parse_reservation(m) for m in msgs]
    assert parsed[2] is None, "hourly summary must be skipped"
    r = parsed[1]
    assert r["city"] == "العبور الجديدة" and r["sector"] == "الحى الرابع و العشرون"
    assert r["block"] == "الحى الرابع و العشرون - منطقة ( T F)"
    assert r["plot"] == "38" and r["area"] == 629 and r["day_count"] == 20
    assert r["project_reserved"] == 482 and r["project_total"] == 495
    assert parsed[3]["features"] == "🔷 ناصية | 🌳 حديقة"
    assert len({plot_key(p) for p in parsed if p}) == 6


def test_counter_67():
    """The message behind today's gap (msg 16244): raw Telegram text, no URL after the last line."""
    r = parse_reservation(messages()[-1])
    assert (r["day_count"], r["city"], r["sector"]) == (67, "العاشر من رمضان", "منطقة المال و الاعمال(عمارات)")
    assert (r["block"], r["plot"], r["area"]) == ("منطقة المال و الاعمال - منطقة CA", "31", 500)
    assert (r["down_payment"], r["project_reserved"], r["project_total"]) == ("31K $", 102, 473)


def test_normalize():
    assert normalize("القاهرة الجديدة") == normalize("القاهره الجديده")
    # madinty's "حدائق العاشر" uses ي + combining hamza (U+0654); Telegram uses the single letter ئ
    assert normalize("حدائق العاشر") == normalize("حدائق العاشر")
    assert normalize("أسوان") == normalize("أسوان")  # ا + hamza = أ
    assert normalize("الامتداد الجنوبى بالقرب من ديستركت 5") == normalize("الامتداد الجنوبي بالقرب من ديستركت ٥")


def test_match():
    tg = {"city": "القاهرة الجديدة", "sector": "الامتداد الجنوبى بالقرب من ديستركت 5", "plot": "163", "area": 594}
    rows = [
        {"id": 9414, "city": "القاهره الجديده", "region": "الامتداد الجنوبى بالقرب من ديستركت 5", "plot": "163", "area": 594.2, "status": "متاح"},
        {"id": 1, "city": "السادات", "region": "المحور المركزى", "plot": "163", "area": 500, "status": "متاح"},
        {"id": 2, "city": "القاهره الجديده", "region": "منطقة أخرى", "plot": "163", "area": 700, "status": "متاح"},
    ]
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [9414] and confident
    # region named differently in the dashboard -> single candidate, but not confident
    rows[0]["region"] = "ديستركت 5 جنوب"
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [9414] and not confident
    # ...until the alias is learned
    assert match(tg, rows, region_alias="ديستركت 5 جنوب")[1]


def test_match_real_rows():
    # real rows from the dashboard for q=163 (q is a substring search across all cities)
    rows = [{"id": i, "plot": p, "city": c, "region": r, "neighborhood": n, "area": a, "status": "available"}
            for i, p, c, r, n, a in [
                (23000, "163", "العبور الجديدة", "الحى 24 -منطقة TJ", "—", 469.1),
                (21690, "163A", "اسيوط الجديدة", "التوسعات الشمالية المجاورة الرابعة الحى الخامس", "المجاورة A", 456.0),
                (17854, "163-5", "السادات", "الحى المتميز", "المجاورة ٥", 630.0),
                (17432, "163-2", "السادات", "الحى المتميز", "المجاورة ٢", 630.0),
                (9414, "163", "القاهره الجديدة", "الامتداد الجنوبى بالقرب من ديستركت 5", "—", 594.2),
                (1251, "163", "القاهره الجديدة", "الحى الرابع منطقة بيت وطن Q", "—", 437.5),
            ]]
    cases = [
        ("العبور الجديدة", "الحى 24 -منطقة TJ", "المنطقة TJ", 469, 23000),
        ("أسيوط الجديدة", "التوسعات الشمالية المجاورة الرابعة الحى الخامس", "منطقة A", 456, 21690),
        ("السادات", "الحى المتميز", "المجاورة 5", 630, 17854),
        ("السادات", "الحى المتميز", "المجاورة 2", 630, 17432),
        ("القاهرة الجديدة", "الامتداد الجنوبى بالقرب من ديستركت 5", "الامتداد الجنوبى بالقرب من ديستركت 5", 594, 9414),
    ]
    for city, sector, block, area, want in cases:
        tg = {"city": city, "sector": sector, "block": block, "plot": "163", "area": area}
        pool, confident = match(tg, rows)
        assert [c["id"] for c in pool] == [want] and confident, (block, pool)
    # a neighborhood that doesn't exist never falls back to another one
    tg = {"city": "السادات", "sector": "الحى المتميز", "block": "المجاورة 3", "plot": "163", "area": 630}
    assert match(tg, rows)[0] == []


def test_same_plot_number():
    from app.dashboard import same_plot_number
    assert same_plot_number("163-5", "163", "المجاورة 5")
    assert not same_plot_number("163-5", "163", "المجاورة 3")
    assert same_plot_number("163A", "163", "منطقة A")
    assert same_plot_number("0163", "163")
    assert same_plot_number("163-5", "163-5")
    assert not same_plot_number("1635", "163", "المجاورة 5")
    assert not same_plot_number("163-5", "163-2", "المجاورة 5")
    # العاشر من رمضان puts the neighborhood first: "CA23"
    assert same_plot_number("CA23", "23", "منطقة المال و الاعمال - منطقة CA")
    assert not same_plot_number("CB23", "23", "منطقة المال و الاعمال - منطقة CA")
    assert not same_plot_number("CA123", "23", "منطقة CA")
    assert same_plot_number("ca-23", "CA23")


def test_match_prefix_rows():
    """Real rows for q=23 in العاشر من رمضان (2026-10-28). Telegram: plot 23, block "... منطقة CA", 500 m²."""
    region = "منطقة المال و الاعمال (عمارات)"
    rows = [{"id": i, "plot": p, "city": "العاشر من رمضان", "region": region, "neighborhood": n, "area": a,
             "status": "available"} for i, p, n, a in [
        (21313, "123CC", "المجاورة CC", 438.7), (21358, "23CD", "المجاورة CD", 562.6),
        (21405, "23CE", "المجاورة CE", 500.0), (21213, "23CC", "المجاورة CC", 556.2),
        (3488, "CB23", "المجاورة CB", 483.4), (3420, "CA23", "المجاورة CA", 500.0)]]
    tg = {"city": "العاشر من رمضان", "sector": "منطقة المال و الاعمال(عمارات)",
          "block": "منطقة المال و الاعمال - منطقة CA", "plot": "23", "area": 500}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [3420] and confident, pool
    tg["block"] = "منطقة المال و الاعمال - منطقة CF"
    assert match(tg, rows)[0] == []


def test_match_spaced_neighborhood_code():
    """Real العبور rows for q=38 (2026-10-28). Telegram writes the code with a space: "منطقة ( T I)".
    It used to fall back to the bare "38" in district TJ and suggest that one."""
    rows = [{"id": i, "plot": p, "city": "العبور الجديده", "region": r, "neighborhood": n, "area": a,
             "status": "reserved"} for i, p, r, n, a in [
        (22875, "38", "الحى 24 -منطقة TJ", "—", 481.6),
        (3310, "TG38", "الحى الرابع و العشرون", "المجاورة TG", 645.8),
        (3172, "TH38", "الحى الرابع و العشرون", "المجاورة TH", 500.0),
        (3047, "TI38", "الحى الرابع و العشرون", "المجاورة TI", 645.8),
        (2931, "TF38", "الحى الرابع و العشرون", "المجاورة TF", 628.6)]]
    tg = {"city": "العبور الجديدة", "sector": "الحى الرابع و العشرون", "plot": "38", "area": 629}
    # TF38 is 628.6 m² ~ 629 -> confident. TI38 is 645.8 m² -> right plot, but unsure until confirmed.
    for code, want, sure in (("( T I)", 3047, False), ("( T F)", 2931, True)):
        tg["block"] = f"الحى الرابع و العشرون - منطقة {code}"
        pool, confident = match(tg, rows)
        assert [c["id"] for c in pool] == [want] and confident == sure, (code, pool, confident)
    tg["block"], tg["area"] = "الحى الرابع و العشرون - منطقة ( T I)", 645
    assert match(tg, rows)[1], "within 1 m² -> confident"
    tg["area"] = 629
    # a code the dashboard doesn't have -> nothing, and never the TJ plot as a suggestion
    tg["block"] = "الحى الرابع و العشرون - منطقة ( T K)"
    assert match(tg, rows)[0] == []
    # Telegram's own TJ block still finds the bare "38" in district TJ
    tg.update(sector="الحى 24 -منطقة TJ", block="المنطقة TJ", area=481)
    assert [c["id"] for c in match(tg, rows)[0]] == [22875]


def test_match_code_before_arabic_word():
    """Real العاشر من رمضان rows for q=45 (2026-11-02): the code sits before "فيلات" in the block,
    "منطقة (CC) فيلات". It used to be missed, so CC45 was "not found"."""
    region = "مركز المال و الاعمال (فيلات)"
    rows = [{"id": i, "plot": p, "city": "العاشر من رمضان", "region": region, "neighborhood": n, "area": a,
             "status": "available"} for i, p, n, a in [(3651, "CD45", "المجاورة CD", 819.7),
                                                         (3578, "CC45", "المجاورة CC", 575.3)]]
    tg = {"city": "العاشر من رمضان", "sector": region, "block": "مركز المال و الاعمال - منطقة (CC) فيلات",
          "plot": "45", "area": 575}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [3578] and confident, pool
    tg["block"] = "مركز المال و الاعمال - منطقة (CE) فيلات"
    assert match(tg, rows)[0] == []


def test_match_three_part_number():
    """Real السادات rows (2026-11-02): the dashboard numbers الحى المتميز plots "35-1-1" (number, المجاورة,
    sub-plot) and Telegram says plot 35, block "المجاورة 1- منطقة B". It used to suggest B35 in another region."""
    rows = [{"id": i, "plot": p, "city": "السادات", "region": r, "neighborhood": n, "area": a, "status": "available"}
            for i, p, r, n, a in [(17328, "35-1-1", "الحى المتميز", "المجاورة 1", 625.0),
                                  (17329, "35-1-2", "الحى المتميز", "المجاورة 1", 663.1),
                                  (17330, "35-1-3", "الحى المتميز", "المجاورة 1", 629.5),
                                  (4496, "B35", "المحور المركزى الثانى", "", 558.0)]]
    tg = {"city": "السادات", "sector": "الحى المتميز", "block": "المجاورة 1- منطقة B", "plot": "35", "area": 625}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [17328] and confident, pool
    tg["area"] = 640  # none of the sub-plots -> unsure, nothing picked
    assert not match(tg, rows)[1]


def test_match_region_from_block():
    """Real السادات rows (2026-10-28): 🏘 says "المحور المركزى" but the dashboard region is the block's
    part before " - "."""
    region = "المحور المركزى الثانى"
    rows = [{"id": i, "plot": p, "city": "السادات", "region": r, "neighborhood": "", "area": a, "status": s}
            for i, p, r, a, s in [
                (4834, "E29", region, 500.0, "available"), (4675, "D29", region, 500.0, "reserved"),
                (4588, "C29", region, 500.0, "available"), (4490, "B29", region, 510.0, "reserved"),
                (21057, "29-4", "الحى الرابع - حى الزهور", 600.3, "available")]]
    tg = {"city": "السادات", "sector": "المحور المركزى", "block": "المحور المركزى الثانى - منطقة D",
          "plot": "29", "area": 500}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [4675] and confident, pool
    # a block whose first part is NOT the region stays unsure (suggestion only)
    tg["block"] = "المحور المركزى - منطقة D"
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [4675] and not confident, pool


def test_match_region_inside_block():
    """Real أسوان الجديدة row (2026-11-02): 🏘 "الحى السياحى", block "منطقة 350 فدان - جنوب الحى السياحى - منطقة (2)";
    the dashboard region is the block's last two parts."""
    rows = [{"id": "113", "plot": "44", "city": "اسوان الجديدة", "region": "جنوب الحى السياحى - منطقة (٢)",
             "neighborhood": "", "area": 530.5, "status": "available"},
            {"id": "7213", "plot": "244", "city": "اسوان الجديدة", "region": "الحى السياحى - منطقة 350 فدان - منطقة 1",
             "neighborhood": "", "area": 500.0, "status": "available"}]
    tg = {"city": "أسوان الجديدة", "sector": "الحى السياحى", "plot": "44", "area": 530,
          "block": "منطقة 350 فدان - جنوب الحى السياحى - منطقة (2)"}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["113"] and confident, pool
    tg["block"] = "منطقة 350 فدان - شمال الحى السياحى - منطقة (2)"  # a part that isn't the region -> unsure
    assert not match(tg, rows)[1]


def test_match_region_with_block_code():
    """Real القاهرة الجديدة rows (2026-12-15): madinty "الحى الرابع منطقة بيت وطن E" = 🏘 + the block's code (E)."""
    rows = [{"id": i, "plot": "3", "city": "القاهرة الجديدة", "region": f"الحى الرابع منطقة بيت وطن {code}",
             "neighborhood": "", "area": a, "status": "reserved"} for i, code, a in [("1456", "E", 623.1), ("1170", "Q", 623.1)]]
    tg = {"city": "القاهرة الجديدة", "sector": "الحى الرابع منطقة بيت وطن", "block": "الحى الرابع - منطقة (E)",
          "plot": "3", "area": 623.1}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["1456"] and confident, pool
    tg["block"] = "الحى الرابع - منطقة (N)"  # a letter neither region has: never confident
    assert not match(tg, rows)[1]


def test_match_ordinal_neighborhood_with_letter():
    """Real أسيوط الجديدة row (2026-12-15): block "المجاورة الرابعة A" is madinty 151A, المجاورة A."""
    region = "التوسعات الشمالية المجاورة الرابعة الحى الخامس"
    rows = [{"id": "21678", "plot": "151A", "city": "اسيوط الجديدة", "region": region, "neighborhood": "المجاورة A",
             "area": 486.3, "status": "reserved"},
            {"id": "21679", "plot": "151B", "city": "اسيوط الجديدة", "region": region, "neighborhood": "المجاورة B",
             "area": 486.3, "status": "available"},
            {"id": "34062", "plot": "151", "city": "اسيوط الجديدة", "region": "التوسعات الجنوبية الشرقية - منطقة بيت الوطن",
             "neighborhood": "", "area": 685.82, "status": "reserved"}]
    tg = {"city": "أسيوط الجديدة", "sector": region, "block": "الحى الخامس - المجاورة الرابعة A", "plot": "151", "area": 486.3}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["21678"] and confident, pool
    tg["block"] = "الحى الخامس - المجاورة الرابعة B"
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["21679"] and confident, pool


def test_match_region_wrapped_in_mantiqa():
    """Real دمياط الجديدة row (2026-12-15): madinty "منطقة غرب المدينة (E)" = block "غرب المدينة - منطقة ( E )"."""
    rows = [{"id": "42", "plot": "54", "city": "دمياط الجديدة", "region": "منطقة غرب المدينة (E)", "neighborhood": "",
             "area": 509.01, "status": "reserved"},
            {"id": "43", "plot": "54", "city": "دمياط الجديدة", "region": "منطقة غرب المدينة (B)", "neighborhood": "",
             "area": 509.01, "status": "reserved"}]
    tg = {"city": "دمياط الجديدة", "sector": "غرب المدينة", "block": "غرب المدينة - منطقة ( E )", "plot": "54", "area": 509.01}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["42"] and confident, pool
    tg["block"] = "غرب المدينة - منطقة ( J )"  # a letter neither region has: never confident
    assert not match(tg, rows)[1]


def test_match_ordinal_neighborhood():
    """Real أسيوط الجديدة rows (2026-11-10): block "المجاورة الرابعة" (a word, not a digit) and 🏘
    "الحى السادس مجاورة (4-5)"; madinty has "37-4" in "الحى السادس - المجاورة 4 - 5"."""
    region = "الحى السادس - المجاورة 4 - 5"
    rows = [{"id": i, "plot": p, "city": "اسيوط الجديدة", "region": r, "neighborhood": n, "area": a, "status": "available"}
            for i, p, r, n, a in [(16942, "37-5", region, "المجاورة 5", 546.0),
                                  (17279, "237-4", region, "المجاورة 4", 546.0),
                                  (17079, "37-4", region, "المجاورة 4", 546.0),
                                  (21900, "373B", "التوسعات الشمالية", "المجاورة B", 521.3),
                                  (16927, "22-5", region, "المجاورة 5", 528.6),
                                  (17027, "122-5", region, "المجاورة 5", 527.7)]]
    tg = {"city": "أسيوط الجديدة", "sector": "الحى السادس مجاورة (4-5)", "block": "المجاورة الرابعة",
          "plot": "37", "area": 546}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [17079] and confident, pool
    tg.update(block="المجاورة الخامسة", plot="22", area=529)
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [16927] and confident, pool
    tg.update(block="المجاورة الخامسة", plot="37", area=546)
    assert [c["id"] for c in match(tg, rows)[0]] == [16942]
    from app.dashboard import _key
    assert _key("الحى السادس مجاورة (4-5)") == _key(region) == "الحي السادس مجاوره 4 5"
    assert _key("المنطقة الشمالية") == "منطقه الشماليه"  # non-ordinal words are kept


def test_match_letter_suffix_by_area():
    """Real أكتوبر الجديدة rows (2026-11-10): Telegram names no neighborhood ("154", block "منطقة عمرانى 2 - الحى الثانى"),
    madinty has 154A/154B; only the area tells them apart. The region is 🏘 + the block's last part."""
    region = "منطقة عمرانى 2 جنوب طريق الواحات - الحي الثاني"
    rows = [{"id": i, "plot": p, "city": "اكتوبر الجديدة", "region": r, "neighborhood": n, "area": a, "status": "available"}
            for i, p, r, n, a in [(4222, "154", "الاب تاون", "", 623.3), (18230, "154A", region, "المجاورة A", 743.9),
                                  (18867, "154B", region, "المجاورة B", 500.0), (19043, "330B", region, "المجاورة B", 638.5),
                                  (18406, "330A", region, "المجاورة A", 537.5)]]
    tg = {"city": "أكتوبر الجديدة", "sector": "منطقة عمرانى 2 جنوب طريق الواحات", "plot": "154", "area": 744,
          "block": "منطقة عمرانى 2 - الحى الثانى"}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [18230] and confident, pool
    tg["area"] = None  # a guessed suffix with no area is never confident
    assert not match(tg, rows)[1]
    # 330: the block doesn't say "الحى الثانى", so the region isn't proven: a suggestion only
    tg.update(plot="330", area=638, block="منطقة عمرانى 2 جنوب طريق الواحات")
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == [19043] and not confident, pool
    # ...unless the user linked that region before ("اربط وحدّث")
    assert match(tg, rows, region)[1]
    # a block that names a neighborhood never takes another letter
    tg.update(plot="154", area=744, block="منطقة عمرانى 2 - الحى الثانى - المجاورة B")
    assert [c["id"] for c in match(tg, rows)[0]] != [18230]


def test_match_letter_suffix_by_block():
    """Real review rows (2026-12-11..14): madinty has 565A and 565B with the same area and region, and the channel
    posted "565" twice. Only the block tells them apart: "منطقة عمرانى 2 - الحى الثانى" is A, the bare sector is B."""
    region = "منطقة عمرانى 2 جنوب طريق الواحات - الحي الثاني"
    rows = [{"id": i, "plot": p, "city": "اكتوبر الجديدة", "region": region, "neighborhood": n, "area": 500.0,
             "status": "reserved"} for i, p, n in [("18641", "565A", "المجاورة A"), ("19278", "565B", "المجاورة B")]]
    tg = {"city": "أكتوبر الجديدة", "sector": "منطقة عمرانى 2 جنوب طريق الواحات", "plot": "565", "area": 500,
          "block": "منطقة عمرانى 2  - الحى الثانى"}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["18641"] and confident, pool
    tg["block"] = "منطقة عمرانى 2 جنوب طريق الواحات"
    pool, confident = match(tg, rows, region)  # the region alias the user taught on 2026-11-10
    assert [c["id"] for c in pool] == ["19278"] and confident, pool
    # the hint is only a tie-breaker for that city: another city's identical block names no code
    tg.update(city="العبور الجديدة")
    assert not match(tg, [dict(r, city="العبور الجديدة") for r in rows], region)[1]


def test_feddan_is_not_a_neighborhood_code():
    """Real المنيا الجديدة row (2026-11-11): block "المجاورة الرابعة بالحى الأول" (code 4) and a madinty region
    "منطقة 1360 فدان بالامتداد" with a bare "157": 1360 is a size, so it must not contradict code 4."""
    from app.dashboard import _codes
    assert _codes("منطقة 1360 فدان بالامتداد") == [] and _codes("منطقة 350 فدان - منطقة (2)") == ["2"]
    rows = [{"id": "10362", "plot": "157", "city": "المنيا الجديدة", "region": "منطقة 1360 فدان بالامتداد",
             "neighborhood": "", "area": 572.8, "status": "available"}]
    tg = {"city": "المنيا الجديدة", "sector": "منطقة 1360 فدان بالامتداد", "block": "المجاورة الرابعة بالحى الأول",
          "plot": "157", "area": 573}
    pool, confident = match(tg, rows)
    assert [c["id"] for c in pool] == ["10362"] and confident, pool


def test_header_with_count():
    """Real msg 12721 (2026-11-11): "تم حجز 1 قطعة" instead of "تم حجز قطعة"."""
    from app.parser import parse_reservation, why_unparsed
    text = """🏗 تم حجز 1 قطعة (إجمالي اليوم : 110 – 55% من الهدف)

🏙 المنصورة الجديدة
🏘 المرحلة الثالثة
• المربع: المرحلة الثالثة - منطقة 2
• رقم القطعة: 74
• المساحة: 540 م²
• التميز: 🔷 ناصية | 🌳 حديقة
• المقدم: 33K $

🕒 تاريخ التحديث: 2026-09-27 16:36"""
    r = parse_reservation(text)
    assert r and (r["city"], r["plot"], r["area"], r["day_count"]) == ("المنصورة الجديدة", "74", 540.0, 110), r
    many = text.replace("تم حجز 1 قطعة", "تم حجز 2 قطعة")
    assert parse_reservation(many) is None and "أكتر من قطعة" in why_unparsed(many)
    assert parse_reservation(text + "\n• رقم القطعة: 75") is None


def test_dashboard_page():
    from app.dashboard import parse_plots_page
    html = """<table><thead><tr><th></th><th>#</th><th>رقم<br>القطعة</th><th>الموقع</th><th>المنطقة</th>
      <th>المجاورة</th><th>المساحة (م²)</th><th>الحالة</th><th>الإجراءات</th></tr></thead><tbody>
      <tr><td><input type=checkbox></td><td>9414</td><td>163</td><td>القاهره الجديده</td><td>ديستركت 5</td><td>—</td>
      <td>m² 594.20</td><td><button class="dropdown-toggle">محجوز</button><ul><li>متاح</li><li>محجوز</li></ul></td>
      <td><a href="/ar/dashboard/land_plots/9414/edit">تعديل</a></td></tr></tbody></table>"""
    [r] = parse_plots_page(html)
    assert (r["id"], r["plot"], r["area"], r["status"]) == ("9414", "163", 594.2, "reserved")



def test_area_formats():
    """Areas over 1000 come with a thousands separator: "1,050" used to read as 1."""
    from app.parser import _number
    for text, want in [("1,050 م²", 1050), ("1،050 م²", 1050), ("١٬٠٥٠ م²", 1050), ("1 050 م²", 1050),
                       ("12,345.6 م²", 12345.6), ("594.20 م²", 594.2), ("594,20 م²", 594.2), ("١٢٣٤٫٥ م²", 1234.5),
                       ("594 م²", 594), ("1050", 1050)]:
        assert _number(text) == want, (text, _number(text))
    msg = next(m for m in messages() if "المساحة: 629" in m)
    assert parse_reservation(msg.replace("المساحة: 629", "المساحة: 1,629"))["area"] == 1629

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("✓", name)
