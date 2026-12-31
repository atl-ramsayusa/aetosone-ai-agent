# AetosOne AI Agent

## How it works

- **Finds devices by itself.** It reads your areas and devices from Home Assistant and picks up new ones as you add them. A device needs an area, and so do the motion and temperature sensors for that room.
- **Local rules do the routine work**, so fans and lights keep working without internet or AI:
  - Fans start 1 °C above the comfort temperature, speed up as it gets warmer, and stop when the room is empty.
  - AC starts 2 °C above the comfort temperature and stops when the room is empty.
  - Lights come on when someone is there and it is dark. They are bright by day, warm in the evening and dim during sleep time.
  - Ambient lights are any light with "ambient", "mood" or "strip" in its name, or with the label `ambient`.
- **The AI reviews the home** every 30 minutes, or as set under Rules. It adjusts the goals for each room within fixed limits and writes notes on the dashboard. It receives room names, device names and sensor readings.

## Watch only, then control

The agent starts in watch-only mode: the Activity tab lists what it would do and it changes nothing by itself. Press **Let it control devices** when you agree with what you see. Controls you use yourself on the dashboard work in both modes.

## The dashboard

- **Rooms**: readings, devices and sensors of each room. **Room settings and schedule** holds the room's own comfort temperature, starting points, light levels, sleep time and weekly schedule. Empty fields follow the general rules. The schedule comes before the AI and the room's settings.
- **Devices**: search and filter everything. Under **Settings**, choose the room, whether the agent may control the device, and its lowest and highest values. "Other devices you can add" lists plugs, blinds, speakers and more that you can hand over. A room you choose here is saved in Home Assistant.
- **Rules**: the general rules for every room, the limits and the AI review.
- **AI providers**: see below.
- **Activity**: what happened, what the agent would have done, and why.

## What it never does

- It never touches locks, alarms, valves, garage doors, gates or cameras.
- It leaves alone any device that an automation you have switched on already controls. Switch that automation off and the agent takes over.
- After someone changes a device by hand, it leaves it alone for 60 minutes, or the time set under Rules.
- It changes a device at most once a minute and 12 times an hour, or the number set under Rules.
- It ignores plugs, switches, blinds, speakers and other devices until you hand them over on the Devices tab or give them the label `aetosone_ai`. A switch with "light", "lamp" or "bulb" in its name counts as a light.

## AI providers

1. Press **Add provider** and choose a vendor, or enter a URL.
2. Enter the key and press **Save and test**.
3. When the connection works, all models of the provider are loaded and stored in the drop-down. Choose one and press **Save**. The agent then asks that model for a first answer.

The first provider is the main AI. The others are backups, asked in order when the ones above fail. Providers with a problem are behind the line below the working ones.

- **Find local AI** looks for Ollama, LM Studio, llama.cpp and vLLM on this machine and your home network. Models that are running, installed and served by Ollama Cloud are listed separately.
- Keys are kept only in this app's private storage, are sent only to that service, and are never shown again.

If none answers, the agent uses the AI set under Settings > System > AI in Home Assistant. Without any AI, the local rules still run. A local model without a graphics card can take minutes to answer.

Powered by [www.aetostechlabs.com](https://www.aetostechlabs.com)
