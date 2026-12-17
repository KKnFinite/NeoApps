import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch

from app import create_app
from app.extensions import db
from app.models import (
    Gateway,
    GatewaySortMatrix,
    SortDateOperation,
    SortTimelineSettings,
    SortTimelineSortSetting,
)
from app.services.neosubzero_weather import (
    _cached_fetch,
    _forecast_cards,
    clear_neosubzero_weather_cache,
    current_weather_theme,
    neosubzero_weather_context,
    parse_aviation_weather_metar,
    preliminary_frost_risk,
    preliminary_frost_trends,
)


class NeoSubZeroWeatherTest(unittest.TestCase):
    def setUp(self):
        config = type(
            "TestConfig",
            (),
            {
                "SECRET_KEY": "test",
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SQLALCHEMY_TRACK_MODIFICATIONS": False,
                "DEFAULT_GATEWAY_CODE": "RFD",
                "DEFAULT_GATEWAY_TIMEZONE": "America/Chicago",
            },
        )
        self.app = create_app(config)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.gateway = Gateway(code="RFD", name="RFD", is_active=True)
        db.session.add(self.gateway)
        db.session.flush()
        clear_neosubzero_weather_cache()

    def tearDown(self):
        clear_neosubzero_weather_cache()
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def test_reported_gust_stage_and_precipitation_boundaries(self):
        for gust, stage in ((24,None),(25,1),(30,1),(31,2),(44,2),(45,3),(70,3),(None,None)):
            with self.subTest(gust=gust):
                current = parse_aviation_weather_metar([dict(icaoId="KRFD", wdir=270, wspd=18, wgst=gust)])
                self.assertEqual(current["wind_parts"]["stage"], stage)
                self.assertEqual(current["wind"], f"270° 18 G{gust} kt" if gust is not None else "270° 18 kt")
        self.assertEqual(parse_aviation_weather_metar([{}])["wind"], "")
        self.assertEqual(parse_aviation_weather_metar([dict(wdir=0,wspd=0)])["wind"], "000° 0 kt")
        for token, label in (("-RA","Light rain"),("RA","Moderate rain"),("+RA","Heavy rain"),
                             ("-SN","Light snow"),("SN","Moderate snow"),("+SN","Heavy snow"),
                             ("FZRA","Moderate freezing rain"),("-FZDZ","Light freezing drizzle"),
                             ("PL","Ice pellets"),("+RASN","Heavy rain + snow"),
                             ("-RA PL","Light rain · Ice pellets"),("VCSH FG HZ","None reported")):
            with self.subTest(token=token):
                row = dict(icaoId="KRFD", reportTime="2026-11-26T06:54:00Z", wxString=token)
                self.assertEqual(parse_aviation_weather_metar([row])["metar_precip"], label)
        raw = dict(reportTime="2026-11-26T06:54:00Z", rawOb="METAR KRFD 260654Z 27018G28KT 10SM -RASN OVC012 RMK +PL")
        self.assertEqual(parse_aviation_weather_metar([raw])["metar_precip"], "Light rain + snow")
        self.assertIsNone(parse_aviation_weather_metar(None)["metar_precip"])

    def test_precipitation_requires_present_weather_evidence(self):
        partial = dict(icaoId="KRFD", reportTime="2026-12-02T03:54:00Z", temp=0)
        self.assertIsNone(parse_aviation_weather_metar([partial])["metar_precip"])
        for weather, expected in (
            ("10SM CLR RMK AO2 PWINO", None),
            ("10SM // OVC012", None),
            ("NIL=", None),
            ("10SM CLR PROB30 +TSRA", "None reported"),
            ("10SM CLR FM020600 -FZRA", "None reported"),
            ("4SM -SN RMK PWINO", "Light snow"),
            ("2SM +TSRAGR", "Heavy rain + hail with thunderstorm"),
        ):
            with self.subTest(weather=weather):
                row = dict(icaoId="KRFD", reportTime="2026-12-02T03:54:00Z",
                           rawOb=f"METAR KRFD 020354Z 27018G28KT {weather}")
                self.assertEqual(parse_aviation_weather_metar([row])["metar_precip"], expected)

    def test_observed_sky_and_ceiling(self):
        for raw, sky, ceiling in (
            ("FEW022 SCT080 OVC095", "Overcast", "9,500 ft"),
            ("-SN BKN006 OVC012", "Overcast", "600 ft"),
            ("SCT020 RMK BKN002", "Scattered", "None reported"),
            ("VV003", "Obscured", "300 ft"),
            ("VV///", "Obscured", "Unavailable"),
            ("CLR", "Clear", "None reported"),
            ("", "Unavailable", "Unavailable"),
        ):
            current = parse_aviation_weather_metar([{"rawOb": "METAR KRFD " + raw}])
            self.assertEqual((current["sky_conditions"], current["ceiling"]), (sky, ceiling))

    def test_aviation_weather_metar_parsing(self):
        current = parse_aviation_weather_metar(
            [
                {
                    "icaoId": "KRFD",
                    "reportTime": "2026-09-01T01:00:00Z",
                    "temp": 0,
                    "dewp": -2,
                    "wdir": 240,
                    "wspd": 12,
                    "wgst": 20,
                    "visib": "10+",
                    "wxString": "-SN",
                    "clouds": [
                        {"cover": "BKN", "base": 1800},
                        {"cover": "OVC", "base": 3500},
                    ],
                    "fltCat": "MVFR",
                    "rawOb": "METAR KRFD sample",
                }
            ]
        )
        self.assertTrue(current["available"])
        self.assertEqual(current["temperature"], "32°F")
        self.assertEqual(current["dewpoint"], "28°F")
        self.assertEqual(current["spread"], "4°F")
        self.assertEqual(current["relative_humidity"], "86%")
        self.assertEqual(current["wind"], "240° 12 G20 kt")
        self.assertEqual(current["visibility"], "10+ SM")
        self.assertEqual(current["conditions"], "-SN")
        self.assertEqual(current["sky"], "BKN 1,800 · OVC 3,500")
        self.assertEqual(current["sky_conditions"], "Overcast")
        self.assertEqual(current["ceiling"], "1,800 ft")
        self.assertEqual(current_weather_theme(current), "snow")

    def test_retired_heuristic_never_claims_a_model_prediction(self):
        low = preliminary_frost_risk(
            temperature_f=48,
            dewpoint_spread_f=14,
            relative_humidity=52,
            wind_mph=10,
            conditions="Clear",
        )
        medium = preliminary_frost_risk(
            temperature_f=36,
            dewpoint_spread_f=5,
            relative_humidity=72,
            wind_mph=10,
            conditions="Mostly Clear",
        )
        high = preliminary_frost_risk(
            temperature_f=30,
            dewpoint_spread_f=2,
            relative_humidity=92,
            wind_mph=3,
            conditions="Clear",
        )
        for result in (low,medium,high,preliminary_frost_risk()):
            self.assertEqual(result['level'],'UNAVAILABLE')
            self.assertIsNone(result['score'])
            self.assertFalse(result['physical_frost_probability'])
            self.assertIn('not a trained FROST prediction',result['explanation'])

    def test_legacy_heuristic_levels_cannot_become_prediction_trends(self):
        rows = preliminary_frost_trends(
            (
                {"time": "0100", "frost_risk": {"level": "LOW"}},
                {"time": "0200", "frost_risk": {"level": "MEDIUM"}},
                {"time": "0300", "frost_risk": {"level": "MEDIUM"}},
                {"time": "0400", "frost_risk": {"level": "LOW"}},
            )
        )
        self.assertEqual(
            [row["frost_risk"]["trend_label"] for row in rows],
            ["", "", "", ""],
        )
        self.assertTrue(all(row['frost_risk']['level']=='UNAVAILABLE' for row in rows))

    def test_current_theme_uses_observation_not_forecast_conditions(self):
        metar = [{
                "reportTime": "2026-09-01T01:00:00Z",
                "temp": -1,
                "dewp": -8,
                "wspd": 4,
                "wxString": "",
                "clouds": [{"cover": "SKC"}],
                "rawOb": "METAR KRFD 010100Z 00004KT 10SM SKC M01/M08",
            }]
        snapshot = {
            "metar": {"value": metar, "stale": False, "error": None},
            "forecast": {"value": {}, "stale": False, "error": None},
        }
        future_snow = ({"sort_date": date(2026, 9, 2), "conditions": "Heavy Snow"},)
        with patch("app.services.neosubzero_weather._weather_snapshot", return_value=snapshot), patch(
            "app.services.neosubzero_weather._forecast_cards", return_value=future_snow
        ):
            weather = neosubzero_weather_context(self.gateway, now=datetime(2026, 9, 1, tzinfo=timezone.utc))
        self.assertEqual(weather["future_forecast"][0]["conditions"], "Heavy Snow")
        self.assertEqual(weather["theme"], "clear-cold")

    def test_cache_reuses_fresh_data_and_falls_back_to_last_good(self):
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        calls = []

        def loader(*, now):
            calls.append(now)
            if len(calls) == 1:
                return {"value": "good"}
            raise RuntimeError("provider down")

        first = _cached_fetch(
            "test_weather",
            timedelta(minutes=5),
            timedelta(hours=1),
            loader,
            now=now,
        )
        fresh = _cached_fetch(
            "test_weather",
            timedelta(minutes=5),
            timedelta(hours=1),
            loader,
            now=now + timedelta(minutes=4),
        )
        stale = _cached_fetch(
            "test_weather",
            timedelta(minutes=5),
            timedelta(hours=1),
            loader,
            now=now + timedelta(minutes=6),
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(first["value"], {"value": "good"})
        self.assertFalse(fresh["stale"])
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["value"], {"value": "good"})

    def test_forecast_uses_active_sort_days_and_cross_midnight_windows(self):
        operation = SortDateOperation(
            sort_date=date(2026, 9, 1),
            gateway_id=self.gateway.id,
            gateway_code="RFD",
            sort_name="night",
        )
        timeline = SortTimelineSettings(
            gateway_id=self.gateway.id,
            gateway_code="RFD",
        )
        db.session.add_all([operation, timeline])
        db.session.flush()
        db.session.add(
            SortTimelineSortSetting(
                settings_id=timeline.id,
                gateway_id=self.gateway.id,
                gateway_code="RFD",
                sort_name="night",
                sort_window_start_local=time(18, 0),
                sort_window_end_local=time(6, 0),
            )
        )
        for weekday in ("tuesday", "wednesday", "thursday", "monday"):
            db.session.add(
                GatewaySortMatrix(
                    gateway_id=self.gateway.id,
                    gateway_code="RFD",
                    day_of_week=weekday,
                    sort_name="night",
                    is_active=True,
                )
            )
        db.session.commit()
        periods = []
        for day, hour in ((1, 18), (2, 1), (2, 18), (3, 18), (7, 18)):
            periods.append(
                {
                    "startTime": f"2026-09-{day:02d}T{hour:02d}:00:00-05:00",
                    "endTime": f"2026-09-{day:02d}T{hour + 1:02d}:00:00-05:00",
                    "temperature": 30 + day,
                    "temperatureUnit": "F",
                    "dewpoint": {"unitCode": "wmoUnit:degC", "value": -2},
                    "relativeHumidity": {
                        "unitCode": "wmoUnit:percent",
                        "value": 95 if day == 2 and hour == 1 else 70,
                    },
                    "probabilityOfPrecipitation": {"unitCode": "wmoUnit:percent", "value": day},
                    "windDirection": "NW",
                    "windSpeed": "3 mph" if day == 2 and hour == 1 else "10 mph",
                    "shortForecast": "Chance Snow",
                }
            )
        payload = {
            "hourly": {"properties": {"periods": periods}},
            "grid": {
                "properties": {
                    "windGust": {
                        "uom": "wmoUnit:km_h-1",
                        "values": [
                            {
                                "validTime": "2026-09-01T23:00:00+00:00/PT1H",
                                "value": 32.187,
                            }
                        ],
                    }
                }
            },
        }
        with self.app.test_request_context("/neosubzero/ucc"):
            cards = _forecast_cards(
                self.gateway,
                operation,
                payload,
                now=datetime(2026, 9, 1, 12, tzinfo=timezone.utc),
            )
        self.assertEqual(
            [card["sort_date"] for card in cards],
            [date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3), date(2026, 9, 7)],
        )
        self.assertTrue(all(card["window_label"] == "18:00–06:00" for card in cards))
        self.assertEqual([hour["time"] for hour in cards[0]["hours"]], ["1800", "0100"])
        self.assertEqual(
            cards[0]["hours"][0]["frost_risk"]["trend_label"],
            "",
        )
        self.assertEqual(cards[0]["hours"][-1]["frost_risk"]["trend_label"], "")
        self.assertTrue(all(len(card["hours"]) == 1 for card in cards[1:]))
        self.assertEqual(cards[0]["gust"], "G20 mph")
        self.assertEqual(cards[0]["wind"], "NW 10 mph → NW 3 mph")

        # From Monday's current sort, the fourth future sort is the following
        # Monday. The seven-day management view still shows only Tue–Thu.
        operation.sort_date = date(2026, 8, 31)
        now = datetime(2026, 8, 31, 23, tzinfo=timezone.utc)
        snapshot = {"metar": {"value": None, "stale": False},
                    "forecast": {"value": payload, "stale": False}}
        with patch("app.services.neosubzero_weather._weather_snapshot", return_value=snapshot):
            forecast = neosubzero_weather_context(self.gateway, operation, now=now)
            self.assertEqual([card["date_label"] for card in forecast["future_forecast"]],
                             ["TUE SEP 01", "WED SEP 02", "THU SEP 03"])
            monday, = forecast["tv_forecast_extra"]
            self.assertEqual(monday["date_label"], "MON SEP 07")
            self.assertEqual(monday["window_label"], "18:00–06:00")
            self.assertEqual(monday["temperature_range"], "37°F")
            periods.pop()
            monday, = neosubzero_weather_context(self.gateway, operation, now=now)["tv_forecast_extra"]
            self.assertEqual(monday["conditions"], "Forecast unavailable")
            self.assertFalse(monday["hours"])
            snapshot["forecast"]["value"] = None
            outage = neosubzero_weather_context(self.gateway, operation, now=now)
            self.assertFalse(outage["future_forecast"])
            self.assertEqual([card["date_label"] for card in outage["tv_forecast_extra"]],
                             ["TUE SEP 01", "WED SEP 02", "THU SEP 03", "MON SEP 07"])
