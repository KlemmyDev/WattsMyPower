# Changelog

What's changed in each release of WattsMyPower. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions are dates (`2026.10.10`, then `.1`, `.2` for a second release that day), and a beta's tag adds `-beta`
(`v2026.10.10-beta`, then `-beta.2`). Nightly installs follow `main` and aren't listed here.

## [Unreleased]

The first public beta. WattsMyPower runs one home's system every day; this is the first release for everyone else.
Everything below is new. When it's released, this heading becomes the beta's version and date.

### Added

- **AI assistants can read your energy data (MCP).** WattsMyPower is a Model Context Protocol server at `/api/v1/mcp`,
  so an assistant on your network, such as Quill, can answer "how much did the panels make this week?" or "what did
  yesterday cost?". It uses an API key from **Settings → Developers**, sees only what that key may read, and can't
  change anything. Quill finds WattsMyPower on the network by itself.
- **Other apps can show what each room is using.** An API key can be given **Devices and rooms**, to read each
  appliance's and smart plug's room, its power right now and what it has used today. It's off unless you tick it, and it
  can't switch anything.
- **Reading the inverters on your own network.** A separate collector reads a Sungrow SH hybrid (and its battery and
  grid meter) over Modbus TCP through its WiNet-S or WiNet-S2 dongle every minute, with no cloud in between, and keeps
  the raw registers. An optional second, older Sungrow SG-D string inverter (an AC-coupled system) is read through its
  Wi-Fi dongle's encrypted Modbus, and both count. Inverters are found by scanning the network in **Manage →
  Integrations**. A newer SH hybrid that isn't known by name is read with the same registers and shown as untested.
- **GoodWe inverters (untested):** GoodWe's ET-family hybrids (ET, EH, BT, BH) with their battery and meter, and its
  DT-family string inverters (D-NS, XS, DT) as a second system, read on your network over Modbus on UDP port 8899
  (or Modbus TCP on a newer LAN dongle) and found by the same network scan. Their registers follow the `goodwe`
  library that Home Assistant uses; they haven't been tried on a real GoodWe yet.
- **Fronius inverters (untested):** a GEN24 (with its battery) or a Symo or Primo with a Fronius Smart Meter as the
  main inverter, and any Fronius as a second system, read through Fronius' local Solar API and found by the network
  scan. A GEN24 has no daily counters, so its days' solar, charge and discharge are worked out from its lifetime
  counter and power.
- **Overview:** the live power flow as an animated house that follows the weather (and can be made to look like
  yours), today's cost and savings at your rates, the battery's last six hours and the next 24 hours.
- **Your own Overview.** It's built from widgets: the cards from the Solar, Home, Battery, Grid and EV pages (50 to
  start with, each feature cataloguing its own), plus any single reading you choose. Drag and resize them on a grid,
  set each one up, keep several dashboards as tabs, start from a ready-made layout, and arrange a phone's layout apart
  from the computer's. Power flow comes in six styles (the house, a diagram, ribbons, a ring, bars or big figures),
  with which readings it shows (solar, home, grid, battery, the car), whether rooms, the weather and its hours ahead,
  and the last two hours go with them, power in W or always in kW, and what choosing it opens all yours to choose.
  Customising shows each widget at the size it will be, with the side nav out of the way and the tray tucked away
  when you want the whole dashboard. Layouts are kept on the server, so every browser in the house sees the same.
  The Battery widget fits itself to its size rather than stretching: from a 2 × 2 tile with just its ring, through
  its outlook, what it's set to do and its last six hours, up to the whole width with its last 12 hours and the
  figures behind it (what it can still give, what went in and out today, its reserve, health and temperature). As
  with power flow, its settings switch each part on or off: the outlook, the kWh it holds, what it's set to do and
  the shortcuts, the chart and how far back it goes, and each figure. Today so far does the same: at 2 × 2 the
  cost big with the saving under it, then both side by side, then today rate by rate as tiles, a short list or the
  full table as room allows, with switches for the split, each figure's line, the rates and the kind of rates, and
  a choice of which figure leads. Today's energy too: at 2 × 2 one figure, then a row of them, then the grid of
  figures, where your power came from and the day's chart, which gives up its bars, battery level, legend and
  weather in turn where it has less height; each figure and each part of the chart can be switched off. A widget
  can't be made taller than what it has switched on can use, and switching a part off shrinks it to fit. Widgets for
  things that aren't connected (a car, smart plugs, a portable battery, Amber) stay off the dashboard and out of the
  list to add from until they are, and so do their options (the battery's, with no battery). On a phone, Customise
  arranges the phone's layout only.
- **Solar, Home, Battery and Grid pages**, each opening on a summary: what the panels are making against the forecast,
  each string; where the home's power goes, from the inverter and from connected plugs and appliances; the battery's
  level, health, warranty and whether it's the right size; the grid's state, AEMO's wholesale prices and notices,
  voltage and frequency at the house. Under Solar's day the sun's arc shows sunrise, solar noon and sunset against
  what the panels made, and under Home's day your rates (or Amber's prices) show what power cost through it, with
  today's daylight and what power costs now in their summaries.
- **Battery controls:** standby, a floor it won't discharge below, or charging from the grid, for a set time, then
  back to normal. They stand aside while iSolarCloud has the battery.
- **Outages and warnings:** power outages and planned work near you from your electricity network, matched to your
  street on your own server: Energex and Ergon Energy (Queensland), Ausgrid, Endeavour Energy and Essential Energy
  (NSW), Evoenergy (ACT), CitiPower, Powercor, Jemena, United Energy and AusNet Services (Victoria), SA Power
  Networks, TasNetworks, Western Power and Horizon Power (WA). They come from each network's public outage map
  (unofficial feeds, which may change), drawn around your house with the areas that are off. Choosing one shows it in
  full and links to it on the network's own site (the outage itself on Energex, Ausgrid, Essential Energy, AusNet
  Services and Western Power; elsewhere the network's map or list for its suburb). The Bureau of Meteorology's
  warnings for your district and council area (its detailed storm warnings, in the cities that have them); one for
  another part of your district shows as nearby, with how far away, and stays out of the outlook. Queensland Fire
  Department bushfire warnings.
- **Plan:** today and the next two days of solar, home use, battery and cost from Open-Meteo's forecast, calibrated to
  your system and learning how your roof turns sunshine into solar, with the best times to use power and warnings
  when the battery will run down or won't fill.
- **History:** a calendar-year heatmap by solar, self-sufficiency, grid import, savings or weather; any day in
  5-minute steps; CSV downloads; history imported from iSolarCloud's exports.
- **Bills:** the current billing period day by day against a budget, ways to lower the bill, what grid power costs
  by hour, the next few bills, and the return on your system. Rates are single rate or time of use, entered by hand
  or found on Energy Made Easy. NEM12 smart meter files can replace the inverter's figures where they cover a day.
  Amber Electric customers can follow Amber's prices.
- **Home devices:** TP-Link Tapo plugs (KLAP and TPAP) and Shelly plugs and meters read on your network; Home
  Assistant's measured devices; Hisense (ConnectLife) washers and dryers; Bluetti (Bluetooth) and EcoFlow (cloud)
  portable batteries. Each shows when it runs, what it uses, and its usual days and times.
- **Electrolux, AEG and +home (Westinghouse) appliances** through Electrolux Group's official developer API (cloud:
  there's no local way). Fridges and freezers show their temperatures, doors and alerts; washers, dryers,
  dishwashers and ovens when they run and how long they've left; air conditioners whether they're on and the room's
  temperature. Connect with an API key and refresh token from developer.electrolux.one (see the README's Home
  section). None of them report their power, so no energy is recorded for them.
- **Electric vehicles:** a Tesla over the server's Bluetooth or through Tessie, charged from spare solar a step at a
  time (Standard, Quick, Steady or Custom timing), with each charge and trip logged and the car's day charted, and
  drawn in the garage. Each Tesla brings its own car details; cars aren't added by hand. The EV page opens on a
  summary like the other pages that shows plainly whether the car's asleep, awake or charging, how it's connected
  with a countdown to its next check, and the spare sun filling a chunk for each amp it could charge at.
- **Hyundai and Kia (untested):** each car's charge, range, plug and charging, read through Bluelink or Kia Connect
  as their apps do (with hyundai_kia_connect_api), on the EV page and in the garage, and charged from spare solar with
  the same modes and timing as a Tesla, by starting and stopping it (their cloud can't set the current). Newer cars
  need the app's PIN to start and stop. Genesis isn't supported yet.
- **BYD (untested):** each BYD's charge, range and charging, read through BYD's cloud as the BYD app does (with
  pyBYD), on the EV page and in the garage. Read only: BYD's cloud can't stop a charge or set its current.
- **Manage → Data:** everything both databases hold, table by table.
- **Sign-in** with one household account, created on the first visit, and a set-up guide for the inverter, system,
  rates, location and billing period.
- **Install and updates:** one command on Linux (including Raspberry Pi and Proxmox LXC), a Mac or Windows 11 (in
  WSL). Updates back up both databases first, and can be started from **Manage → System → Updates**. Releases come on
  three channels: nightly, beta and stable.
- A dark and a light theme, drag-to-zoom on every day chart, and layouts for phones.
- **Notifications** (Settings → Notifications): be told when the grid goes down and comes back, the battery runs low, the
  house buys a lot from the grid, or the inverter stops answering. They arrive as your phone's or computer's own
  notifications (Web Push, free, no account), and can also go to an ntfy topic or a webhook. Each can be switched off,
  has its own numbers, and waits for a problem to last before it speaks; quiet hours and a daily limit keep it from
  being noisy, and a history shows how each channel took everything sent. The dashboard can be saved to the home screen
  as an app, which an iPhone needs for notifications.
- **Off-grid status and history:** whether the house is on the grid or running without it (a blackout), shown on the Grid
  page, the nav and the Overview, with a list of each time it happened.
- **Embed** (Settings → Embed): the live power summary in four looks, to show in a frame on another page.
- **API keys for other apps** (Settings → Developers): make a key for an app on your network, such as the Home Hub family
  dashboard, and choose what it may read (live power, history, costs and savings, the forecast, insights, and the
  system's details, which are off unless you tick them). It reads through a read-only `/api/v1` and can't change
  anything. Only a hash of each key is kept, the list shows when each was last used, and removing one stops it at once.
  See [docs/developers.md](docs/developers.md).

### Known issues

- Battery controls are on for the SH-RS hybrids they were written for, and used at home on an SH5.0RS. On any other
  model they're off until turned on for that inverter, as they haven't been tried there.
- Hisense ConnectLife has no public API: it's read the way its app reads it, and can stop working if Hisense changes
  it.
- Electrolux appliances are read from Electrolux's cloud, within its free tier's 5,000 requests a day: each
  appliance every 5 minutes, so about 15 appliances at most on one account.
- The WiNet-S2 sometimes repeats the same readings for a few minutes. Those are left out, so charts show a short gap.
- Only one app should talk to the inverter over Modbus at a time.
- Outages don't cover the Northern Territory yet, and bushfire warnings cover Queensland only. The networks' outage
  feeds aren't official APIs: one can stop working until the dashboard catches up. Plan comparison leaves out
  controlled load and demand charges.
- Bluetooth in a Proxmox LXC needs a one-time set-up on the Proxmox host (see the README).
- Windows 10 isn't supported.

[Unreleased]: https://github.com/KlemmyDev/WattsMyPower/commits/main
