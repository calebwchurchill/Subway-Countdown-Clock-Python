from flask import Flask, request, render_template_string
import csv
import io
import math
import zipfile
import requests
from datetime import datetime, timezone, timedelta
from geopy.geocoders import Nominatim
from google.transit import gtfs_realtime_pb2
from google.protobuf.message import DecodeError

app = Flask(__name__)

# --------------------------------------------------
# CONFIG
# --------------------------------------------------

GTFS_STATIC_URL = "https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip"

GTFS_REALTIME_FEEDS = [
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs",
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-ace",
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-bdfm",
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-nqrw",
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-l",
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-7",
    "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs-g",
]

WALKING_SPEED_MPS = 1.4
WALK_TIME_BUFFER_SECONDS = 180
NEARBY_STATION_RADIUS_METERS = 150

LINE_COLORS = {
    "A": "#0039A6", "C": "#0039A6", "E": "#0039A6",
    "B": "#FF6319", "D": "#FF6319", "F": "#FF6319", "M": "#FF6319",
    "N": "#FCCC0A", "Q": "#FCCC0A", "R": "#FCCC0A", "W": "#FCCC0A",
    "L": "#A7A9AC",
    "1": "#EE352E", "2": "#EE352E", "3": "#EE352E",
    "4": "#00933C", "5": "#00933C", "6": "#00933C",
    "7": "#B933AD",
    "G": "#6CBE45",
    "J": "#996633", "Z": "#996633",
    "S": "#808183",
}

# --------------------------------------------------
# UTILS
# --------------------------------------------------

def haversine(lat1, lon1, lat2, lon2):
    R = 6371000
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def geocode_address(address):
    geolocator = Nominatim(user_agent="nyc-subway-clock")
    location = geolocator.geocode(address)
    if not location:
        raise ValueError("Could not geocode address")
    return location.latitude, location.longitude


# --------------------------------------------------
# STATIC GTFS (parents + stop mapping)
# --------------------------------------------------

def load_stations_and_parents():
    resp = requests.get(GTFS_STATIC_URL, timeout=20)
    resp.raise_for_status()

    parents = {}
    stop_to_parent = {}

    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        with z.open("stops.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, "utf-8")):
                if row.get("location_type") == "1":
                    parents[row["stop_id"]] = {
                        "name": row["stop_name"],
                        "lat": float(row["stop_lat"]),
                        "lon": float(row["stop_lon"]),
                    }
                elif row.get("parent_station"):
                    stop_to_parent[row["stop_id"]] = row["parent_station"]

    return parents, stop_to_parent


STATIONS, STOP_TO_PARENT = load_stations_and_parents()

# --------------------------------------------------
# CORE LOGIC
# --------------------------------------------------

def estimate_walk_time_seconds(lat1, lon1, lat2, lon2):
    return int(haversine(lat1, lon1, lat2, lon2) / WALKING_SPEED_MPS) + WALK_TIME_BUFFER_SECONDS


def find_nearest_station(lat, lon):
    return min(
        STATIONS.items(),
        key=lambda s: haversine(lat, lon, s[1]["lat"], s[1]["lon"])
    )


def find_nearby_stations(lat, lon):
    return [
        sid for sid, s in STATIONS.items()
        if haversine(lat, lon, s["lat"], s["lon"]) <= NEARBY_STATION_RADIUS_METERS
    ]


def get_next_trains(parent_station_ids, earliest_time):
    best = {}

    for feed_url in GTFS_REALTIME_FEEDS:
        try:
            resp = requests.get(feed_url, timeout=10)
            if resp.status_code != 200:
                continue

            feed = gtfs_realtime_pb2.FeedMessage()
            feed.ParseFromString(resp.content)

        except (requests.RequestException, DecodeError):
            continue

        for entity in feed.entity:
            if not entity.trip_update:
                continue

            route = entity.trip_update.trip.route_id

            for stu in entity.trip_update.stop_time_update:
                if not (stu.arrival and stu.arrival.time):
                    continue

                parent = STOP_TO_PARENT.get(stu.stop_id)
                if not parent or parent not in parent_station_ids:
                    continue

                direction = (
                    "Uptown" if stu.stop_id.endswith("N")
                    else "Downtown" if stu.stop_id.endswith("S")
                    else None
                )
                if not direction:
                    continue

                arrival = datetime.fromtimestamp(stu.arrival.time, tz=timezone.utc)
                if arrival < earliest_time:
                    continue

                key = (route, direction, parent)
                if key not in best or arrival < best[key]:
                    best[key] = arrival

    now = datetime.now(timezone.utc)
    results = []
    for (route, direction, parent), arrival in best.items():
        results.append({
            "route": route,
            "direction": direction,
            "minutes": max(0, int((arrival - now).total_seconds() / 60)),
            "color": LINE_COLORS.get(route, "#fff"),
            "station": STATIONS[parent]["name"],
        })

    return sorted(results, key=lambda r: r["minutes"])


# --------------------------------------------------
# WEB UI
# --------------------------------------------------

HTML = """
<!doctype html>
<html>
<head>
<title>NYC Subway Countdown</title>
<style>
body {
  margin: 0;
  height: 100vh;
  background: #1f1f1f;
  color: #ffd800;
  font-family: Helvetica, Arial, sans-serif;
  display: flex;
  justify-content: center;
  align-items: center;
}
.container {
  width: 100%;
  max-width: 540px;
  padding: 2rem;
}
h1 {
  color: white;
  text-align: center;
}
form {
  text-align: center;
}
.clock {
  background: black;
  border-radius: 8px;
  padding: 1rem;
  margin-top: 1rem;
}
.row {
  display: grid;
  grid-template-columns: 3.5rem 1fr auto;
  align-items: center;
  padding: 0.6rem 0;
  border-bottom: 1px solid #333;
}
.row:last-child {
  border-bottom: none;
}
.bullet {
  width: 2.4rem;
  height: 2.4rem;
  border-radius: 50%;
  display: flex;
  justify-content: center;
  align-items: center;
  font-weight: bold;
  font-size: 1.3rem;
  color: black;
}
.meta {
  font-size: 0.75rem;
  color: #aaa;
}
.station, .walk {
  text-align: center;
  color: white;
}
.walk {
  color: #bbb;
  font-size: 0.9rem;
}
.toggle {
  color: #bbb;
  font-size: 0.9rem;
  margin-top: 0.5rem;
}
</style>
</head>
<body>
<div class="container">
  <h1>🚇 Subway Countdown</h1>

  <form method="post">
    <input name="address" placeholder="Enter NYC address" size="32" required><br><br>
    <label class="toggle">
      <input type="checkbox" name="nearby" {% if nearby %}checked{% endif %}>
      Include nearby lines (station complex)
    </label><br><br>
    <button type="submit">Find trains</button>
  </form>

  {% if station %}
    <div class="station">{{ station }}</div>
    <div class="walk">Walk time: {{ walk }} min</div>

    <div class="clock">
      {% for r in results %}
      <div class="row">
        <div class="bullet" style="background: {{ r.color }}">{{ r.route }}</div>
        <div>
          {{ r.direction }}
          <div class="meta">{{ r.station }}</div>
        </div>
        <div style="font-size:2.2rem;font-weight:bold">{{ r.minutes }}m</div>
      </div>
      {% endfor %}
    </div>
  {% endif %}
</div>
</body>
</html>
"""

@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        lat, lon = geocode_address(request.form["address"])

        nearest_id, nearest_station = find_nearest_station(lat, lon)
        nearby_enabled = "nearby" in request.form

        station_ids = (
            find_nearby_stations(lat, lon)
            if nearby_enabled
            else [nearest_id]
        )

        walk = estimate_walk_time_seconds(
            lat, lon,
            nearest_station["lat"], nearest_station["lon"]
        )

        earliest = datetime.now(timezone.utc) + timedelta(seconds=walk)
        results = get_next_trains(station_ids, earliest)

        return render_template_string(
            HTML,
            station=nearest_station["name"],
            walk=walk // 60,
            results=results,
            nearby=nearby_enabled
        )

    return render_template_string(HTML, nearby=False)


if __name__ == "__main__":
    app.run(debug=True)
