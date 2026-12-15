# Set Up Your AirBear Receiver

AirBear shows the aircraft, ships, drones, weather balloons and APRS stations that your own receiver hears, and the
messages aircraft send: a Raspberry Pi with one to seven small USB radios. Setting one up takes a single command, and removing it takes one more.

## What you need

- A **Raspberry Pi 3, 4, 5 or Zero 2 W**. Their built-in Bluetooth lets AirBear connect to the receiver without a
  network.
- A **microSD card**, 8 GB or larger.
- An **RTL-SDR USB dongle with a 1090 MHz antenna**, for aircraft.
- Optionally, a **second RTL-SDR dongle with a 2-meter (144 MHz) antenna**, for APRS: stations, the weather
  stations, repeaters and other objects they put on the map, and the messages between them.
- Optionally, an **RTL-SDR dongle with a marine VHF (162 MHz) antenna**, for ships. AIS carries about as far as
  you can see from the antenna, so this one earns its keep near the coast, a harbour, a big river or the Great
  Lakes. Each dongle does one job, so ships need a dongle of their own.
- Optionally, one or two more **RTL-SDR dongles with an airband antenna**, for the messages aircraft send: one for
  classic ACARS around 131 MHz, one for VDL Mode 2 at 136.975 MHz. Near an airport you will hear hundreds an hour;
  anywhere under an airway you will hear some. A VHF airband whip, or a quarter-wave one 55 cm (21.6 in) long, is
  best; a 2-meter or 1090 MHz antenna hears the nearer aircraft. A Pi 4 or 5 runs both decoders beside the others; a
  Zero 2 W probably can't run them with ADS-B.
- Optionally, in the United States, an **RTL-SDR dongle with a 978 MHz antenna**, for UAT: the light aircraft that
  use 978 MHz instead of 1090, and the traffic the FAA's ground stations rebroadcast on it. A spare 1090 MHz
  antenna works tolerably at 978 MHz. A dongle with a built-in 1090 MHz filter (FlightAware's Pro Stick Plus, for
  one) doesn't hear 978 MHz at all, so use one without a filter.
- Optionally, an **RTL-SDR dongle with a 400 MHz antenna**, for weather balloons. Weather services launch
  radiosondes twice a day, at about 7 am and 7 pm Eastern, and each one flies for two to three hours and can be heard
  a hundred miles or more away once it's up. A quarter-wave whip 18.6 cm (7.3 in) long is enough; a 70 cm amateur
  antenna also works. A dongle with a temperature-compensated crystal (a TCXO: RTL-SDR Blog's V3, NooElec's SMArt
  v5) stays on frequency; others can drift too far. A TCXO helps APRS, AIS, ACARS and VDL2 too.
- Optionally, a **TCXO dongle and a 70 cm (UHF) antenna for DMR radios**: Baofeng's DM-32UV and other DMR handhelds,
  their positions, calls, text messages and voices, on 441.000 MHz (the US national DMR simplex calling channel) or a
  frequency you choose, such as a repeater's. DMR decodes only within about 2 kHz of the channel, so the dongle needs
  a TCXO (Nooelec's NESDR SMArt, RTL-SDR Blog's V3 or V4); a 70 cm amateur antenna, or a quarter-wave whip 17 cm
  (6.7 in) long, is enough. Most receivers hear only the radios their owner and neighbours carry.
- Optionally, a **dongle of its own for Spectrum**: a window about 2 MHz wide on whatever that antenna hears, levels
  in dBFS (they move when the gain does; they are not dBm). It takes the dongle, the way DMR does. The antenna has to
  match the band: a 1090 MHz antenna is nearly deaf on broadcast FM and on airband. It opens on 98.500 MHz until you
  move it.
- RTL-SDR Blog's **V4 and V4L** need a newer rtl-sdr library than Raspberry Pi OS 12 has: the V4 works only on
  Raspberry Pi OS 13, and the V4L on neither yet. The V3 works on both.
- With more than three dongles, a **powered USB hub** for them. A Pi 5 gives its USB ports 1.6 A in all with its 27 W
  power supply (0.6 A with a 15 W one), a Pi 4 gives 1.2 A, and each dongle draws about 0.3 A. A USB 2 hub keeps
  clear of the 2.4 GHz noise USB 3 makes, where Bluetooth and the Wi-Fi adapter listen.
- AirBear switches on a dongle's bias tee, which powers an amplifier at the antenna through the coax, only for
  weather balloons (`SONDE_BIAS_TEE`). An amplifier on any other antenna needs power of its own.
- Optionally, a **USB Wi-Fi adapter that can listen in monitor mode**, for drones. Drones broadcast Remote ID over
  Bluetooth or Wi-Fi; the Pi's own Bluetooth hears the first kind without anything extra, and DJI drones use the
  second. A MediaTek MT7610U adapter (Panda's PAU0B, Alfa's AWUS036ACHM) is reported to work on a Pi on both
  Raspberry Pi OS 12 and 13. An MT7612U adapter, such as the dual-band one The Pi Hut sells for the Pi, works on 12;
  on the newer kernel 13 brings it has been reported to hear nothing in monitor mode. The Pi's own Wi-Fi can't do
  this.
- Optionally, a **USB GPS**, so the receiver knows where it is. It's handy when the receiver travels with you.

## 1. Install Raspberry Pi OS

1. Install [Raspberry Pi Imager](https://www.raspberrypi.com/software/) on your computer.
2. Choose your Raspberry Pi, then **Raspberry Pi OS Lite (64-bit)**, under *Raspberry Pi OS (other)*. The desktop
   version works too; it needs to be the 64-bit one.
3. In Imager's customisation settings, set a hostname (`airbear`, say), a username and password, and your Wi-Fi,
   and turn on SSH.
4. Write the card, put it in the Pi, and switch it on. Give it a couple of minutes to start the first time.

## 2. Install AirBear

Plug the dongles (and the GPS, if you have one) into the Pi. Then connect to the Pi from your computer's terminal,
using the hostname and username you chose:

```
ssh you@airbear.local
```

and run:

```
curl -fsSL https://acgao.com/content/files/airbear/dist/install.sh | sudo sh
```

This downloads AirBear and the radio software it needs from Raspberry Pi OS, and starts the receiver. Then it asks
whether to set up the dongles in the AirBear app or here. Press Return for the app, and go on to step 3: the app
listens on each dongle to find which antenna is on which, and asks the rest.

If you'd rather set them up on the Pi, type `here` (or run `sudo airbear setup` any time), and it asks a few things:

- **What each dongle is for.** AirBear listens on each dongle for 20 seconds, for aircraft at 1090 MHz and, when
  there are dongles to spare, for UAT at 978 MHz (10 seconds), VDL2 at 136.975 MHz, ACARS at 131.550 and 130.025
  MHz, and ships at 162 MHz, and suggests an answer for each: aircraft, APRS stations, ships, ACARS, VDL2, UAT
  aircraft, weather balloons, DMR radios or nothing. Press Return to agree. Nothing can be heard from a balloon most of
  the day, or from a DMR radio until someone transmits, so choose those dongles yourself. With several dongles to tell apart this takes a few minutes.
- **Your APRS frequency.** Pick your region: 144.39 MHz in North America, 144.8 MHz in Europe and Africa, and so on.
- **Your region for aircraft messages**, if a dongle is for ACARS or VDL2: North America, Europe or Japan, which
  chooses the channels each listens to, or type the frequencies yourself.
- **Which frequencies to watch for balloons**, if a dongle is for them: scan the whole band for any balloon, or watch
  your nearest launch site's frequency, which finds its balloon sooner. [sondehub.org](https://sondehub.org) shows
  the launch sites and what each one flies. If the balloon dongle's serial number is a number such as `00000001`,
  setup offers to give it one of its own, which the balloon decoder needs; unplug it and plug it back in
  afterwards.
- **The DMR frequency**, if a dongle is for DMR radios: 1 for 441.000 MHz, the US national simplex calling channel,
  or type a frequency such as 440.7125 (a repeater's output). The gain starts automatic, lowering itself if a radio
  nearby overloads the dongle and rising again once nothing has for a while (longer each time the same radio
  overloads it again).
- **Whether to use the Wi-Fi adapter for drones**, if it finds one that can listen in monitor mode and isn't how
  the Pi reaches your network. Press Return to agree.
- **Where the receiver is.** With a GPS, AirBear knows already. Without one, you can type a rough latitude and
  longitude, or skip it.

It finishes by showing how the receiver is doing.

## 3. Connect the app

In AirBear, tap **Sources**, then **Add Receiver**.

- **On your network:** your receiver appears under *On Your Network*. Choose it, then tap **Add**.
- **By Bluetooth:** choose **Bluetooth**, then **Device**. Your receiver appears as *AirBear Receiver*. Bluetooth
  reaches about 30 feet.

For access from other networks, open the receiver in Sources and select **Enable Remote Access**.
Complete Sign in with Apple to authorize the receiver.
AirBear then authorizes this device and selects **Use Remote Access**.
The receiver holds the account session. AirBear holds its own device key.
Authorize each additional device on each receiver that it may use.
Switch **Use Remote Access** off to return to the original local connection.

Then **set up the dongles**. The receiver's page in Sources shows each dongle, its serial number and USB port, what
it's doing and how it's doing. **Set Up Dongles** does the rest:

- If two dongles share a serial number (most come as `00000001`), it gives each one its own first, so the receiver
  can tell them apart however they're plugged in.
- It **listens** on every dongle at once, for aircraft, UAT, aircraft messages, ships and APRS, for about two and a
  half minutes (the feeds pause meanwhile), and suggests a job for each dongle from what it heard. A dongle that hears
  next to nothing on any band is suggested as a spare, with a reminder to check its antenna and cable. Nothing can be
  heard from a weather balloon most of the day, so choose the balloon dongle yourself.
- It asks for the settings the jobs need: your APRS region, your region for aircraft messages, the balloon
  frequencies, and, without a GPS, roughly where the receiver is ("Use This iPhone's Location").
- It applies them, and turns on the feeds that now have a dongle.

The first copy of AirBear to manage the receiver claims it, and is given its **admin code**. Your other devices
signed in to the same iCloud Keychain have it too; anyone else needs it to change anything (they can still see how the
receiver is doing). The receiver's page shows the code, and `sudo airbear code` on the Pi shows it too.

Aircraft, ships and stations appear on the map as the receiver hears them. If the receiver has a UAT dongle, tap
**Edit** beside it in Sources and switch on **UAT**: it starts off, like AIS, since most receivers have no dongle
for it. UAT aircraft are drawn like any other aircraft; their card says "UAT", and an aircraft the ground stations
relay (TIS-B or ADS-R) is drawn hollow.

The same dongle hears **FIS-B**, the weather, TFRs and NOTAMs the FAA's ground stations broadcast. Switch on **FIS-B**
the same way and a **Weather** button appears in the dock: METARs (nearest first), TAFs, PIREPs, winds aloft,
AIRMETs and SIGMETs, TFRs and NOTAMs, each as sent with its age, and the radar, lightning and TFRs under **Layers**.
FIS-B sends 1 to 4 kB a second all the time, so over Bluetooth it may slow the other feeds; it's best on the network.

**Weather balloons** appear as they rise, in lime green, with a trail from the launch site: the sonde's type and
serial number, its altitude in feet and kilometres, how fast it's climbing, and the temperature, humidity and pressure
it measures on the way up. A balloon is drawn hollow once it bursts and falls under its parachute, and as a dot once
it has landed, which stays on the map for six hours. Tap **SondeHub** on its card to see the flight as other
listeners do, with where it's expected to land. The **Sonde** feed starts off, like AIS: tap **Edit** beside the
receiver in Sources and switch it on.

**Aircraft messages** appear in a **Messages** panel from the dock (under **More** on a phone, when Weather is there
too): the text aircraft exchange with their airlines and with air traffic control, with gate-out, wheels-off,
wheels-on and gate-in times, weather requests, maintenance reports, clearances and position reports. Each message is
matched to its aircraft when it can be (VDL2 names the aircraft's address; classic ACARS its registration or flight
number), and the aircraft's card then shows its latest messages. ADS-C position reports put an aircraft on the map
even when no ADS-B reaches it. Switch on **ACARS** and **VDL2** in Edit Receiver; they start off, like AIS. Messages are
kept in the app for an hour and never shared. Free text can name people and mention their business, so treat it as
you would an overheard radio; **Show free-text messages** in the panel's menu collapses it.

**Drones** appear too, with their Remote ID: the serial number, height, speed, and where the operator or the take-off
point is when you select one. A new receiver has **Remote ID** switched on. A receiver you added before has it off:
tap **Edit** beside it in Sources and switch it on. The receiver hears drones that broadcast over Bluetooth within a
few hundred feet, and, with the USB Wi-Fi adapter, the ones that broadcast over Wi-Fi, which DJI's do. Your phone can
hear the Bluetooth ones itself: switch on **This Device** in Sources.

**Beyond your receiver.** AirBear can also show traffic that other people's receivers heard and published on the
internet: APRS stations from APRS-IS, gliders and light aircraft from the Open Glider Network, aircraft from adsb.lol,
ships from public AIS streams, and buses from transit agencies that publish GTFS-realtime. Tap **Sources**, then **Add
Internet Source**. Internet traffic is drawn hollow, with a dashed trail and a small globe, so you can always tell it
from what your own radio heard, and it only arrives while AirBear is open. An aircraft or station both heard is two
tracks, and each card says the other is there. Each of these services has its own terms, shown when you add it;
AirBear connects read-only and never sends anything it hears. APRS-IS is run by volunteer amateur radio operators:
AirBear logs in as AIRBEAR (or your own callsign, if you are licensed) and only listens. The **Internet Sources**
switch in Sources turns them all off at once, and the **Internet** tile in Layers hides their traffic without
disconnecting it.

The Open Glider Network's volunteer receivers hear the collision-warning and tracking beacons that gliders, tugs,
paragliders and other light aircraft carry, and publish what they hear; AirBear shows what they hear within 200 km of
you (or the range you choose), with the aircraft's type, its climb, and its registration when the owner
allows it. OGN's device database holds each owner's choices: some aircraft are never shown, and some only by their
address. Coverage is what OGN's receivers hear, so on a weekday, or far from a gliderport, there may be little.
Data: Open Glider Network, under the Open Database License (ODbL); device data: OGN Devices Database, under the Open
Data Commons Attribution License (ODC-BY).

## Checking on it

```
airbear status
```

shows each feed, which dongle it uses, the radios that listen for drones, the GPS fix, Bluetooth, and whether an app
manages the receiver:

```
AirBear receiver 1.0.0 on airbear (192.168.1.20)

  ● ADS-B      active      port 30047, 1 client  dongle 00000001 (detected), SBS on 30003
  ● APRS       active      port 8001  dongle 00000002 (detected)
  ● AIS        active      port 5010  waiting for a dongle
  ● ACARS      active      port 15550  dongle ACARS1 (chosen), on 130.025, 130.450, 131.125, 131.550 and 131.725 MHz, 14 messages in the last minute
  ● VDL2       active      port 15555  dongle VDL2A (detected), on 136.975, 136.650, 136.700 and 136.800 MHz, 31 messages in the last minute
  ● UAT        active      port 30979  dongle 00000004 (detected), raw and FIS-B on 30978
  ● Sonde      active      port 4030  dongle AIRBEAR5 (chosen), DFM17 26038231 at 403.010 MHz, 24.6 km, climbing 5.3 m/s
  ● DMR        active      port 4410, 1 client  dongle 12345678 (chosen), on 441.000 MHz, gain 8 dB (auto), 2 positions and 1 call in the last hour, from 1 radio, voice on 4411, 1 client, 1 call kept (4 s of speech)
  ● Spectrum   active      port 4420, 1 client  dongle 00000005 (chosen), 98.500 MHz, span 2.048 MHz, WFM, VFO 98.500 MHz, squelch open, gain 8 dB (auto)
  ● Remote ID  active      port 3411  Bluetooth hci0, Wi-Fi wlan1 on channel 6, 2 drones in the last minute
  ● GPS        active      port 10110  /dev/ttyUSB0 at 4800 baud, fix 33.64070, -84.42770, 27 satellites
  ● Bluetooth  active      advertising as "AirBear Receiver"
  ● Admin      active      port 30100, 1 client  claimed by Owner's iPhone (sudo airbear code shows the code)
```

`airbear logs` shows what the receiver is doing as it happens.

## Changing settings

- Change what each dongle is for, the APRS frequency, the region for aircraft messages, the balloon frequencies or the
  location on the receiver's page in the app's Sources, or with `sudo airbear setup` on the Pi, which also chooses
  the Wi-Fi adapter for drones. A feed with no dongle simply waits for one; leave it switched off in the app's Sources
  until then.
- Everything else is in `/etc/airbear/airbear.conf`: the Bluetooth name, whether the app may switch the receiver off,
  which GPS to use, the Wi-Fi adapter and channels for drones (`RID_WIFI_DEVICE`, `RID_WIFI_CHANNELS`), the ACARS and
  VDL2 channels and gains (`ACARS_FREQUENCIES`, `VDL2_FREQUENCIES`, `ACARS_GAIN`, `VDL2_GAIN`), the balloon
  frequencies (`SONDE_FREQUENCIES`), and so on. Setting `SONDEHUB_CALLSIGN` shares the balloons your receiver hears
  with [sondehub.org](https://sondehub.org), with the receiver's location, as other balloon listeners' receivers
  do; it's empty at first, which shares nothing. After editing it, run `sudo airbear restart`.

## Updating

Run the install command again. Your settings stay as they are.

## Uninstalling

```
sudo apt purge airbear-receiver
sudo apt autoremove
```

The first command removes AirBear: its services, settings and files, and the user it runs as. The second removes the
radio software it installed, unless something else on the Pi uses it.

## What it installs

- **One package,** `airbear-receiver`, plus the radio software it needs from Raspberry Pi OS (rtl-sdr, SoapySDR and its
  RTL-SDR module, Direwolf, sox, GLib, cJSON and jansson, and the Python packages the balloon decoder uses). It changes nothing else on the Pi,
  except to switch off another ADS-B or UAT decoder (readsb, dump1090 or dump978) if one is running, since it would hold
  the same dongle, and, if you give it a Wi-Fi adapter for drones, to tell NetworkManager to leave that adapter alone.
  Uninstalling AirBear switches that decoder back on and removes that setting.
- **Services** for aircraft, APRS, ships, aircraft messages, UAT, balloons, drones, GPS and Bluetooth, and one the app
  manages the receiver through, which run as their own `airbear` user, never as root. What the app changes that
  needs root (the settings, restarting the radio services, restarting or switching off the Pi) is done by a small
  part of AirBear that checks each request against a fixed list first. The one for drones adds a listening interface, `airbear0`, to the USB Wi-Fi adapter while it
  runs, which takes two network permissions and nothing more.
- **Network ports** with read-only feeds: aircraft on 30047 (readsb JSON, what the app reads) and 30003 (SBS, for
  other apps), APRS on 8001 (KISS), ships on 5010 (NMEA), ACARS on 15550 and VDL2 on 15555 (acarsdec's and dumpvdl2's
  JSON, which ACARS Hub and acars_router read too), UAT on 30979 (dump978 JSON, what the app reads) and 30978 (raw
  frames, which the app reads for FIS-B), balloons on 4030 (JSON), DMR radios on 4410 (JSON) and their calls' voice on 4411 (JSON), drones on 3411 (JSON) and GPS on 10110 (NMEA), plus raw (30002) and Beast (30005) aircraft data for other ADS-B tools. The balloon decoder's own web page
  is on the Pi only (127.0.0.1:5000). Nothing sent to these ports can change the receiver. Port 30100 is where the
  app manages it: anyone can see there how it's doing, and changing anything needs the receiver's admin code. Nothing
  the receiver hears is sent anywhere: the AIS decoder's sharing with the aiscatcher.org community is switched off, the ACARS and
  VDL2 decoders feed nothing but the app (not Airframes, nor any other site), and the balloon decoder shares nothing
  with SondeHub unless you set a callsign for it. The DMR calls' voice is kept in the Pi's memory for an hour, never
  written to a file (though the Pi's swap may take some of it, as it may any program's memory), and is lost when the
  DMR service starts again (changing a DMR setting or the dongles' jobs restarts it); `DMR_VOICE=no` in
  `/etc/airbear/airbear.conf` turns it off.
- **Bluetooth** as *AirBear Receiver*. Over Bluetooth, the app can read those feeds and manage the receiver as it can
  on the network, and, unless you set `ALLOW_SHUTDOWN=no` in `/etc/airbear/airbear.conf`, restart it or switch it
  off.

## If something's not right

- **"waiting for a dongle"** — check that it's plugged in. `lsusb` lists what the Pi sees.
- **No aircraft** — check that the 1090 MHz antenna is on the aircraft dongle. **Listen for Antennas** on the
  receiver's page in Sources (or `sudo airbear setup`) listens on each dongle and tells you which one hears aircraft. If that's not the one you expected, the antennas may be on the
  wrong dongles.
- **Aircraft show only altitude and speed**: the app is reading SBS, which happens with a receiver that hasn't
  been updated, or with another program's ADS-B decoder. Run the install command again; for your own readsb, add
  `--net-json-port 30047` to `NET_OPTIONS` in `/etc/default/readsb`. The app's Sources say "Receiving (SBS)" when
  this is the case.
- **Few APRS stations** — that's normal away from cities and highways. Some places hear one every few minutes,
  others one an hour.
- **No ships** — AIS is line of sight over water. Inland, away from commercial waterways, there's nothing to hear;
  near a port, a ship every second or two is normal. Check that the marine VHF antenna is on the AIS dongle:
  `airbear status` says which dongle each feed uses.
- **No UAT aircraft**: outside the United States that's normal, since nothing transmits on 978 MHz there. In the US,
  `airbear logs` shows what dump978-fa is doing. Near an FAA ground station the receiver hears an uplink every
  second even with no aircraft about, so a silent dongle means the antenna or the dongle (check that it has no
  1090 MHz filter), or a receiver too low or too far from a ground station. Light aircraft fly by day; try a
  weekend afternoon.
- **No FIS-B weather**: it comes in the ground station uplinks that setup listens for on the UAT dongle, so if
  dump978-fa hears none (`airbear logs`), no station is in reach. The app's Weather panel says how many stations it
  hears and when the last uplink came. Each station sends what's near it: METARs and NEXRAD for a few hundred miles,
  CONUS radar and national products less often.
- **No drones**: drones broadcast only while switched on, and Bluetooth reaches a few hundred feet at best; a drone
  in the air a mile away is out of reach. DJI drones broadcast over Wi-Fi, which needs the USB adapter; `airbear
  status` says whether one was found, and "only (no monitor-mode Wi-Fi adapter)" means it wasn't.
- **No messages**: check that the airband antenna is on the ACARS or VDL2 dongle; `airbear status` says which dongle
  each uses and how many messages it heard in the last minute. Far from an airport, an hour can pass between them.
  Near one, too much gain overloads the dongle, which shows as few messages, many of them with errors corrected:
  lower `ACARS_GAIN` or `VDL2_GAIN` in `/etc/airbear/airbear.conf` (30, say) and run `sudo airbear restart`. In Europe,
  run `sudo airbear setup` and choose Europe, whose ACARS and VDL2 channels differ from North America's.
- **No balloons**: they fly only around 00:00 and 12:00 UTC (7 pm and 7 am Eastern Daylight Time), and only
  within a few hundred miles of a launch site; [sondehub.org](https://sondehub.org) shows the sites and what's in the
  air now. `airbear status` says whether the receiver is scanning, watching a frequency, decoding a balloon, or
  waiting because the dongle needs a serial number of its own (the receiver's page in Sources, or `sudo airbear
  setup`, gives it one). A balloon is
  heard best high up, so the first and last few minutes of a flight are often missed.
- **No DMR radios**: DMR is heard only when someone transmits on that frequency, so a quiet hour is normal; `airbear
  status` says what was heard and when. DMR needs a dongle with a TCXO: with any other, `airbear status` and the app
  say "needs a TCXO dongle", and it may hear nothing. If `airbear status` says clipping, a radio nearby is too strong
  for the gain: with `DMR_GAIN=auto` the receiver lowers it itself, between transmissions, when the clipping keeps it
  from decoding (a few percent doesn't), but no lower than 8 dB; with a radio right beside the antenna, or a fixed
  gain, choose a lower `DMR_GAIN` (3 dB) on the dongle's page in Sources or in `/etc/airbear/airbear.conf`. Keep a
  handheld on high power several metres from the receive antenna. A call heard but not its voice: an encrypted call
  has none, and `airbear status` says "voice off" when `DMR_VOICE=no`.
- **No spectrum**: the job takes a dongle of its own, and the picture is only what that antenna hears. Levels are
  dBFS, so a gain change moves every one of them. A 1090 MHz antenna on the FM broadcast band, or an FM filter in
  front of an airband window, shows an empty trace; use an antenna for the band. `airbear status` says the center,
  the span, the mode and whether the squelch is open.
- **The app says another device manages the receiver**: enter its admin code, which the receiver's page shows on
  the device that set it up, and `sudo airbear code` shows on the Pi. `sudo airbear code --reset` makes a new one;
  the next copy of AirBear to manage the receiver claims it.
- **The app says to update the receiver to manage its dongles**: run the install command again.
- **"this needs the 64-bit Raspberry Pi OS"** — write the card again with the 64-bit version.
- **The app doesn't find it by Bluetooth** — move closer, and check that `airbear status` says it's advertising.

## Open source

The receiver includes [readsb](https://github.com/wiedehopf/readsb), the ADS-B decoder, and
[AIS-catcher](https://github.com/jvde-github/AIS-catcher), the AIS decoder, both licensed under the GPL 3;
FlightAware's [dump978-fa](https://github.com/flightaware/dump978), the UAT decoder, licensed under the BSD
2-clause licence, with a Reed-Solomon library inside it licensed under the LGPL 2; and
[radiosonde_auto_rx](https://github.com/projecthorus/radiosonde_auto_rx), the balloon decoder, licensed under the
GPL 3, with a small change by AirBear so every field reaches the app;
[acarsdec](https://github.com/f00b4r0/acarsdec), the ACARS decoder, licensed under the GPL 2,
[dumpvdl2](https://github.com/szpajder/dumpvdl2), the VDL2 decoder, licensed under the GPL 3, and
[libacars](https://github.com/szpajder/libacars), which both use, licensed under the MIT licence; and
[dsd-neo](https://github.com/arancormonk/dsd-neo), the DMR decoder, licensed under the GPL 3 with older ISC and MIT
parts and some whose terms its authors record as unresolved (the author of its EDACS code asks for his written
permission for commercial use), with
[mbelib-neo](https://github.com/arancormonk/mbelib-neo), its vocoder library, licensed under the GPL 2 with older ISC
and BSD-like parts and some ETSI tables whose terms its authors record as unresolved, and PFFFT and Midnight Blue's
TETRA_crypto, which dsd-neo builds in. The receiver's `/usr/share/doc/airbear-receiver/copyright` gives each one's
licence, with dsd-neo's and mbelib-neo's own licensing records beside it. Their source code is at
[acgao.com/content/files/airbear/dist/readsb-3.16.17.tar.gz](https://acgao.com/content/files/airbear/dist/readsb-3.16.17.tar.gz),
[acgao.com/content/files/airbear/dist/AIS-catcher-0.70.tar.gz](https://acgao.com/content/files/airbear/dist/AIS-catcher-0.70.tar.gz),
[acgao.com/content/files/airbear/dist/dump978-fa-11.1.tar.gz](https://acgao.com/content/files/airbear/dist/dump978-fa-11.1.tar.gz),
[acgao.com/content/files/airbear/dist/radiosonde_auto_rx-1.9.0.tar.gz](https://acgao.com/content/files/airbear/dist/radiosonde_auto_rx-1.9.0.tar.gz),
[acgao.com/content/files/airbear/dist/acarsdec-4.6.tar.gz](https://acgao.com/content/files/airbear/dist/acarsdec-4.6.tar.gz),
[acgao.com/content/files/airbear/dist/dumpvdl2-2.7.0.tar.gz](https://acgao.com/content/files/airbear/dist/dumpvdl2-2.7.0.tar.gz),
[acgao.com/content/files/airbear/dist/libacars-2.2.1.tar.gz](https://acgao.com/content/files/airbear/dist/libacars-2.2.1.tar.gz),
[acgao.com/content/files/airbear/dist/dsd-neo-2.11.4.tar.gz](https://acgao.com/content/files/airbear/dist/dsd-neo-2.11.4.tar.gz),
[acgao.com/content/files/airbear/dist/mbelib-neo-2.6.2-source.tar.gz](https://acgao.com/content/files/airbear/dist/mbelib-neo-2.6.2-source.tar.gz),
[acgao.com/content/files/airbear/dist/pffft-77a7ecda1f58f041168636c99be3e6e968d984d7.tar.gz](https://acgao.com/content/files/airbear/dist/pffft-77a7ecda1f58f041168636c99be3e6e968d984d7.tar.gz)
and
[acgao.com/content/files/airbear/dist/TETRA_crypto-defed030f6155ac70ff5d8bea97b348cb92ee1f6.tar.gz](https://acgao.com/content/files/airbear/dist/TETRA_crypto-defed030f6155ac70ff5d8bea97b348cb92ee1f6.tar.gz),
with AirBear's changes at
[acgao.com/content/files/airbear/dist/dump978-std-regex.patch](https://acgao.com/content/files/airbear/dist/dump978-std-regex.patch),
[acgao.com/content/files/airbear/dist/auto_rx-airbear.patch](https://acgao.com/content/files/airbear/dist/auto_rx-airbear.patch)
and
[acgao.com/content/files/airbear/dist/dsd-neo-static-mbelib.patch](https://acgao.com/content/files/airbear/dist/dsd-neo-static-mbelib.patch),
and the scripts that build them in the same folder:
[build-readsb.sh](https://acgao.com/content/files/airbear/dist/build-readsb.sh),
[build-aiscatcher.sh](https://acgao.com/content/files/airbear/dist/build-aiscatcher.sh),
[build-dump978.sh](https://acgao.com/content/files/airbear/dist/build-dump978.sh),
[build-autorx.sh](https://acgao.com/content/files/airbear/dist/build-autorx.sh),
[build-acarsdec.sh](https://acgao.com/content/files/airbear/dist/build-acarsdec.sh),
[build-dumpvdl2.sh](https://acgao.com/content/files/airbear/dist/build-dumpvdl2.sh),
[build-libacars.sh](https://acgao.com/content/files/airbear/dist/build-libacars.sh),
[build-dsd-neo.sh](https://acgao.com/content/files/airbear/dist/build-dsd-neo.sh)
and
[build-mbelib-neo.sh](https://acgao.com/content/files/airbear/dist/build-mbelib-neo.sh).
