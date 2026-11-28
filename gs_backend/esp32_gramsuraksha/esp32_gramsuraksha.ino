// GRAMSURAKSHA ESP32 node: Wi-Fi -> HTTP POST /api/ingest (UNTESTED TEMPLATE: check pins, calibrate, then test).
// Board: ESP32 DevKit (30-pin). Libraries: "DHT sensor library" (Adafruit). WiFi/HTTPClient come with the ESP32 core.
// ELECTRICAL: ESP32 GPIO is 3.3 V and NOT 5 V tolerant.
//  HC-SR04  TRIG GPIO5, ECHO GPIO18 through a 1k/2k divider (5 V -> 3.3 V), VCC from VIN (5 V).
//  Soil (capacitive) AO GPIO34, DHT11 DATA GPIO4, water-level AO GPIO35 (all 3.3 V supply).
//  MQ-7 AO GPIO32 through a 10k/20k divider, heater VCC from VIN (5 V). It is a trend sensor, not a safety alarm.
//  Never drive a pump from a GPIO. Use ADC1 pins only (GPIO32-39): ADC2 stops working while Wi-Fi is on.
#include <WiFi.h>
#include <HTTPClient.h>
#include <DHT.h>

const char* WIFI_SSID = "YOUR_WIFI";
const char* WIFI_PASS = "YOUR_PASSWORD";
const char* API_URL   = "http://192.168.1.50:8000/api/ingest";   // your PC running uvicorn
const char* DEVICE_ID = "esp32-tank-1";                          // registered via POST /api/devices/register
const char* TOKEN     = "PASTE_DEVICE_TOKEN_HERE";               // shown once at registration
const float REF_HEIGHT_CM = 30.0;                                // sensor face to empty tank bottom
const int SOIL_DRY = 3000, SOIL_WET = 1400;                      // raw 12-bit readings: recalibrate!
const int TRIG = 5, ECHO = 18, SOIL = 34, WLVL = 35, MQ7 = 32, DHTPIN = 4;
const unsigned long PERIOD_MS = 5000;

DHT dht(DHTPIN, DHT11);

void wifiUp() {
  if (WiFi.status() == WL_CONNECTED) return;
  WiFi.mode(WIFI_STA); WiFi.begin(WIFI_SSID, WIFI_PASS);
  unsigned long t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) delay(250);   // retried next loop
}

void addNum(String& s, const char* k, float v, bool ok, int dec) {
  s += "\""; s += k; s += "\":";
  if (ok) s += String(v, dec); else s += "null";   // missing reading is null, never 0
  s += ",";
}

void setup() {
  Serial.begin(115200);
  analogReadResolution(12);
  pinMode(TRIG, OUTPUT); pinMode(ECHO, INPUT);
  dht.begin(); wifiUp();
}

void loop() {
  static unsigned long last = 0;
  if (millis() - last < PERIOD_MS) return;
  last = millis(); wifiUp();

  digitalWrite(TRIG, LOW); delayMicroseconds(2);
  digitalWrite(TRIG, HIGH); delayMicroseconds(10); digitalWrite(TRIG, LOW);
  unsigned long us = pulseIn(ECHO, HIGH, 30000UL);
  float dist = us * 0.0343f / 2.0f;
  bool dOk = us > 0 && dist >= 2.0f && dist <= 400.0f;
  float depth = REF_HEIGHT_CM - dist;
  bool wOk = dOk && depth >= -1.0f; if (depth < 0) depth = 0;

  int sraw = analogRead(SOIL);
  float spct = constrain((float)(sraw - SOIL_DRY) / (float)(SOIL_WET - SOIL_DRY) * 100.0f, 0.0f, 100.0f);
  float t = dht.readTemperature(), h = dht.readHumidity();

  String j = "{";
  addNum(j, "distance_cm", dist, dOk, 1); addNum(j, "water_level_cm", depth, wOk, 1);
  addNum(j, "soil_moisture_pct", spct, true, 1);
  addNum(j, "temperature_c", t, !isnan(t), 1); addNum(j, "humidity_pct", h, !isnan(h), 0);
  addNum(j, "mq7_raw", analogRead(MQ7), true, 0);
  j += "\"valid\":"; j += (dOk && !isnan(t) && !isnan(h)) ? "true" : "false"; j += "}";

  if (WiFi.status() != WL_CONNECTED) { Serial.println("no Wi-Fi, skipping"); return; }
  HTTPClient http; http.begin(API_URL);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Id", DEVICE_ID); http.addHeader("X-Device-Token", TOKEN);
  int code = http.POST(j);
  Serial.printf("POST %d  %s\n", code, j.c_str());   // 201 ok, 401 bad token, 422 rejected reading
  http.end();
}
