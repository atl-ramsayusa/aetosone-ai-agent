# Changelog

## 0.4.2

- The dashboard and the documentation show "Powered by www.aetostechlabs.com".
- Home Assistant's watchdog now uses the health check built into the app.
- Every version is now tested against a real Home Assistant, on Intel/AMD and ARM, before it is released.

## 0.4.1

- Testing a provider that was added in an earlier version says why it failed.

## 0.4.0

- Full dashboard with tabs: Rooms, Devices, Rules, AI providers and Activity. All rooms, devices and sensors are shown again.
- Control every device by hand: on and off, fan speed, brightness, light colour, AC mode and temperature, blinds, scenes and vacuums.
- Each room has its own comfort temperature, starting points, light levels, sleep time and weekly schedule, and can opt out of automatic control or the AI.
- Each device can be automatic, only switched off, or never automatic, with lowest and highest values. Rooms can be assigned, and other devices handed over, without labels.
- Activity keeps 1000 entries with their reasons, with search and filters.
- AI providers: enter the URL and key, press Save and test, then choose a model from the list and save it.
- All settings are on the dashboard. The Configuration tab is no longer used.

## 0.3.0

- Simpler page: shows only rooms, devices and AI services that are set up and working. Everything else is behind one line.
- Choose from 24 AI vendors, or enter any address.
- A chosen model is saved and tested by itself.
- Models load by themselves as soon as a key is entered, and the page keeps trying while a service is down.
- Saving one service no longer clears what is typed for another.

## 0.2.1

- Says when an AI service can't be reached, and lists the Ollama on this machine only once.

## 0.2.0

- Choose AI services on the agent's own page: one main and any number of backups, each with a drop-down of all its models.
- Finds Ollama, LM Studio, llama.cpp and vLLM on this machine and the home network, and shows which Ollama models are running.
- Keys are now entered on the agent's page. An Apmix key from the Configuration tab is copied there.

## 0.1.1

- Skips the built-in Generic Thermostat, which is a helper and not an AC. Give it the label `aetosone_ai` if it runs a real heater or cooler.

## 0.1.0

- First version: finds rooms and devices by itself, runs fans, AC, lights and ambient lights by local rules, and lets an AI adjust the goals.
- Starts in watch-only mode.
