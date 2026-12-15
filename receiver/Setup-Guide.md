# Set Up Your AirBear Receiver

AirBear shows what your own receiver hears: aircraft, ships, drones, weather balloons, APRS stations, DMR radios, and the
messages aircraft send. The receiver is a Raspberry Pi with one to nine small USB radios (RTL-SDR dongles). One command
installs it, and one command removes it.

AirBear runs on iPhone, iPad, Mac and Apple Vision Pro.

## What you need

- A **Raspberry Pi 3, 4, 5 or Zero 2 W**. Their built-in Bluetooth lets AirBear connect to the receiver without a
  network. The Zero 2 W has one USB data port, so it needs a USB OTG adapter, and a hub for more than one dongle.
- A **microSD card**, 8 GB or larger.
- An **RTL-SDR USB dongle with a 1090 MHz antenna**, for aircraft.
- Optionally, a **USB GPS**, so the receiver knows where it is. It is useful when the receiver travels with you.
- Optionally, **more dongles** for more jobs. Each dongle does one job, so each job below needs a dongle and an
  antenna of its own.

| Job | Frequency | Antenna | Notes |
|---|---|---|---|
| **APRS** | 144.39 MHz in North America, 144.8 MHz in Europe and Africa | 2-meter (144 MHz) | Stations, the weather stations, repeaters and objects they put on the map, and the messages between them. |
| **Ships (AIS)** | 162 MHz | Marine VHF | AIS reaches about as far as the antenna can see. It is worth a dongle near a coast, a harbor, a big river or the Great Lakes. |
| **Aircraft messages (ACARS)** | Around 131 MHz | Airband | Near an airport you hear hundreds an hour. Under an airway you hear some. |
| **Aircraft messages (VDL2)** | 136.975 MHz | Airband | As for ACARS. A Pi 4 or 5 runs ACARS and VDL2 beside the others. A Zero 2 W probably can't run them with ADS-B. |
| **UAT** (United States only) | 978 MHz | 978 MHz, or a spare 1090 MHz one | Light aircraft that use 978 MHz, the traffic the FAA's ground stations rebroadcast, and FIS-B weather. Use a dongle with no built-in 1090 MHz filter. FlightAware's Pro Stick Plus, for one, hears nothing at 978 MHz. |
| **Weather balloons** | 400 to 406 MHz | 70 cm, or a quarter-wave whip 18.6 cm (7.3 in) long | Weather services launch radiosondes twice a day, at about 00:00 and 12:00 UTC. You can hear one 100 miles or more away once it is up. Use a TCXO dongle. |
| **DMR radios** | 441.000 MHz, or a frequency you choose | 70 cm, or a quarter-wave whip 17 cm (6.7 in) long | Baofeng's DM-32UV and other DMR handhelds: their positions, calls, text messages and voices. Requires a TCXO dongle. Most receivers hear only the radios that their owner and neighbors carry. |
| **Spectrum** | Any | One made for the band you watch | A window about 2 MHz wide on what that antenna hears. It opens on 98.500 MHz. A 1090 MHz antenna is nearly deaf on broadcast FM and airband. |

For the airband jobs, a VHF airband whip is best. A quarter-wave whip 55 cm (21.6 in) long also works. A 2-meter or
1090 MHz antenna hears only the nearer aircraft.

About the dongles:

- **TCXO.** A dongle with a temperature-compensated crystal (a TCXO) stays on frequency. Examples are RTL-SDR Blog's V3
  and Nooelec's NESDR SMArt. DMR requires one, and weather balloons need one. A TCXO also helps APRS, AIS, ACARS and VDL2.
- **RTL-SDR Blog V4 and V4L.** These need a newer rtl-sdr library than Raspberry Pi OS 12 has. The V4 works only on
  Raspberry Pi OS 13. The V4L works on neither yet. The V3 works on both.
- **Power.** Each dongle draws about 0.3 A. A Pi 4 gives its USB ports 1.2 A in total. A Pi 5 gives 1.6 A with its
  27 W power supply, and 0.6 A with a 15 W supply. For more dongles than that, use a powered USB hub. A USB 2 hub
  is best: USB 3 makes noise at 2.4 GHz, where the Pi's Bluetooth and Wi-Fi listen.
- **Antenna amplifiers.** AirBear switches on a dongle's bias tee, which powers an amplifier through the coax, only
  for weather balloons, and only when `SONDE_BIAS_TEE=yes`. An amplifier on any other antenna needs its own power.

For **drones**, the receiver needs nothing extra to hear drones that broadcast Remote ID over Bluetooth. Drones that
broadcast over Wi-Fi, such as DJI's, need a **USB Wi-Fi adapter that can listen in monitor mode**. The Pi's own Wi-Fi
can't do this.

- A MediaTek MT7610U adapter (Panda's PAU0B, Alfa's AWUS036ACHM) is reported to work on a Pi, on both Raspberry Pi OS 12
  and 13.
- An MT7612U adapter works on Raspberry Pi OS 12. On PCs with the newer kernel that Raspberry Pi OS 13 brings, it is
  reported to hear nothing in monitor mode. It is not tested on a Pi with that kernel.

## 1. Install Raspberry Pi OS

1. Install [Raspberry Pi Imager](https://www.raspberrypi.com/software/) on your computer.
2. Choose your Raspberry Pi, then **Raspberry Pi OS Lite (64-bit)**, under *Raspberry Pi OS (other)*. The desktop
   version works too, but it must be the 64-bit version.
3. In Imager's customization settings, set a hostname (`airbear`, for example), a username and a password, and your
   Wi-Fi. Turn on SSH.
4. Write the card, put it in the Pi, and switch the Pi on. The first start takes a few minutes.

## 2. Install AirBear

Plug the dongles, and the GPS if you have one, into the Pi. From your computer's terminal, connect to the Pi with the
hostname and username you chose:

```
ssh you@airbear.local
```

Then run:

```
curl -fsSL https://acgao.com/content/files/airbear/dist/install.sh | sudo sh
```

This downloads AirBear and the radio software it needs from Raspberry Pi OS, and starts the receiver. Then it asks:

```
Set up the dongles in the AirBear app, or here? [app/here]
```

Press Return to set them up in the app, and go to step 3. The app listens on each dongle to find which antenna is on
which, and asks the rest.

### Set up the dongles on the Pi instead

Type `here` at that question, or run `sudo airbear setup` at any time. Setup asks these questions, where they apply:

- **Serial numbers.** Most dongles come with the same serial number, `00000001`. If two dongles share one, setup offers
  to give each a serial number of its own, so that the receiver can tell them apart. Then unplug the dongles and
  plug them in again.
- **What each dongle is for.** With two or more dongles, AirBear listens on each dongle for 20 seconds per band: for
  aircraft at 1090 MHz, and, when it has dongles to spare, for UAT at 978 MHz (10 seconds), VDL2, ACARS and ships. Then
  it suggests a job for each dongle: aircraft, APRS stations, ships, ACARS, VDL2, UAT aircraft, weather balloons,
  DMR radios, spectrum, or nothing. Press Return to agree. Choose the balloon, DMR and spectrum dongles yourself:
  there is nothing to hear from a balloon most of the day, or from a DMR radio until someone transmits. With
  several dongles, this takes a few minutes.
- **Your APRS frequency.** Choose your region: 144.39 MHz in North America, 144.8 MHz in Europe and Africa, and so on.
  Or type a frequency.
- **Your region for aircraft messages**, if a dongle is for ACARS or VDL2: North America, Europe or Japan. The region
  sets the channels each decoder listens to. Or type the frequencies yourself.
- **Which frequencies to watch for balloons**, if a dongle is for them. Scan the whole band, or type your nearest
  launch site's frequency, which finds its balloon sooner. [sondehub.org](https://sondehub.org) shows the launch
  sites and what each one flies.
- **The DMR frequency**, if a dongle is for DMR radios. Type `1` for 441.000 MHz, the US national simplex calling
  channel, or type a frequency such as `440.7125` (a repeater's output). The gain starts on automatic.
- **Whether to use the Wi-Fi adapter for drones**, if setup finds one that can listen in monitor mode and that the Pi
  does not use for its network. Press Return to agree.
- **Where the receiver is**, if it has no GPS fix and no location is set yet. Type a rough latitude and longitude, or
  press Return to skip.

Setup ends with the receiver's status.

## 3. Connect the app

In AirBear, tap **Sources** in the dock, then **Add Receiver**. On an iPhone, Sources can be under **More**. On a Mac,
Sources opens in its own window (⇧⌘,).

- **On your network:** your receiver appears under *On Your Network*. Choose it, then tap **Add**.
- **By Bluetooth:** choose **Bluetooth**, then **Device**. Choose your receiver under *AirBear Receivers*, then tap
  **Add**. Its name is *AirBear Receiver*. Bluetooth reaches about 30 feet.

### Set up the dongles in the app

Tap the receiver in Sources to open its page. The page shows each dongle, with its serial number, its USB port, its
job and how it is doing. Tap **Set Up Dongles**:

1. If two dongles share a serial number, AirBear first gives each one its own.
2. AirBear **listens** on every dongle at once for about 2½ minutes, for aircraft, UAT, aircraft messages, ships and
   APRS. The feeds pause while it listens. Then it suggests a job for each dongle. If a dongle hears almost nothing
   on any band, AirBear suggests it as a spare, and tells you to check its antenna and cable. Choose the weather
   balloon, DMR and spectrum dongles yourself.
3. AirBear asks for the settings the jobs need: your APRS region, your region for aircraft messages, the balloon
   frequencies, the DMR frequency and gain, and the spectrum settings. Without a GPS, it also asks roughly where the
   receiver is (**Use This iPhone's Location**).
4. AirBear applies the settings, and switches on the feeds that now have a dongle.

Aircraft, ships and stations then appear on the map as the receiver hears them.

### The admin code

The first copy of AirBear that connects to the receiver claims it, and gets its **admin code**. Your other devices
that share the same iCloud Keychain have the code too. Anyone else can see how the receiver is doing, but needs the
code to change anything. The receiver's page shows the code. On the Pi, `sudo airbear code` shows it.

### Remote access (optional)

Remote access lets your devices reach the receiver from other networks. It needs receiver version 1.13.0 or later, an
Apple Account, and a device that has the admin code.

1. On the same network as the receiver, or over Bluetooth, open the receiver's page in Sources.
2. Tap **Enable Remote Access** and sign in with Apple. AirBear authorizes this device and switches on **Use Remote
   Access**.
3. To add another device, connect it to the receiver locally once, and tap **Authorize This Device**.

**Remove Access** removes one device. Switch off **Use Remote Access** to go back to the local connection.
**Disconnect Receiver Account** turns remote access off on the receiver.

## Switching feeds on and off

A new receiver starts with ADS-B, APRS, Remote ID and GPS switched on. Set Up Dongles switches on the feeds for each
job it gives a dongle. If you set up the dongles on the Pi instead, switch on the other feeds yourself: in Sources,
open the receiver, tap **Edit**, switch on the feed, and tap **Save**.

A receiver that you added before Remote ID existed has Remote ID switched off. Switch it on the same way.

## What you will see

- **UAT aircraft** look like any other aircraft, and their card says "UAT". An aircraft that the ground stations relay
  (TIS-B or ADS-R) is hollow.
- **FIS-B weather** comes from the same UAT dongle. With FIS-B on, a **Weather** button appears in the dock. It shows
  METARs (nearest first), TAFs, PIREPs, winds aloft, AIRMETs and SIGMETs, TFRs and NOTAMs. **Layers** adds radar,
  lightning, TFRs and advisories to the map. FIS-B sends 1 to 4 kB each second, so over Bluetooth it can slow the
  other feeds. It works best on the network.
- **Weather balloons** are lime green, with a trail from the launch site. The card shows the sonde's type and serial
  number, its altitude, how fast it climbs, and the temperature, humidity and pressure it measures. A balloon is
  hollow after it bursts and falls, and becomes a dot when it lands. The dot stays for six hours. Tap **SondeHub** on
  its card to see the flight on sondehub.org, with its predicted landing point.
- **Aircraft messages** appear in the **Messages** panel in the dock (under **More** on an iPhone). These are the
  messages that aircraft exchange with their airlines and with air traffic control: out, off, on and in times,
  weather, maintenance reports, clearances and position reports. AirBear matches each message to its aircraft when it
  can, and the aircraft's card shows its latest messages. ADS-C position reports put an aircraft on the map even when
  the receiver hears no ADS-B from it. Free text can name people and their business, so treat it as you would an
  overheard radio call. **Show Free-Text Messages**, in the panel's **Filters** menu, collapses it.
- **DMR radios** appear on the map at the positions they send. Their calls and text messages appear in the Messages
  panel, under **DMR**. Tap **Listen Live** to hear calls as they happen, or play a call that the receiver kept.
- **Drones** appear with their Remote ID: the serial number, height and speed, and the operator's or take-off
  position when you select one. The receiver hears Bluetooth drones a few hundred feet away. With the USB Wi-Fi
  adapter, it also hears drones that broadcast over Wi-Fi. Your iPhone can hear Bluetooth drones itself: in Sources,
  under **This iPhone**, switch on **Drones over Bluetooth**.
- **Spectrum** opens from **More › Spectrum**, or from **Open Spectrum** on the spectrum dongle's page. On a Mac it is
  a window (⇧⌘Y). Levels are in dBFS. They move when the gain changes, and they are not dBm.

### History

The receiver keeps a history of what it hears, even when the app is closed. Tap **History** in the dock to search it
or to replay the map. On a Mac, History is a window (⌘Y).

The receiver's page in Sources has the history settings:

- **Record History** is on at first.
- **Keep History For** is 30 days at first. **Keep Voice Recordings** (DMR calls) is 7 days at first.
- With recording off, the receiver keeps the last six hours.
- **Delete All History** deletes it.

The history is in `/var/lib/airbear/history` on the Pi. Uninstalling AirBear deletes it.

### Traffic from the internet

AirBear can also show traffic that other people's receivers publish on the internet. In Sources, tap **Add Internet
Source** and choose one:

- **APRS-IS**: APRS stations. APRS-IS is run by volunteer amateur radio operators. AirBear logs in as AIRBEAR, or as
  your callsign if you are licensed, and only listens.
- **AIS Stream**: ships, from the Norwegian Coastal Administration or another NMEA-over-TCP service.
- **ADS-B (Internet)**: aircraft, from adsb.lol or another service with the same aircraft.json format.
- **Transit**: buses and trains from transit agencies that publish GTFS-realtime.
- **Open Glider Network**: gliders, tugs, paragliders and other light aircraft that carry collision-warning or
  tracking beacons, within 200 km of you or the range you choose.

Internet traffic is hollow, with a dashed trail and a small globe, so you can always tell it from what your own radio
heard. It arrives only while AirBear is open. An aircraft or station that both hear shows as two tracks, and each
card says that the other is there. Each service has its own terms, which AirBear shows when you add it. AirBear
connects read-only and never sends anything that it hears.

The **Internet Sources** switch in Sources turns them all off at once. The **Internet** tile in Layers hides their
traffic without disconnecting. To use internet sources away from Wi-Fi, switch on **Use Cellular Data** in Settings.

OGN coverage is what its volunteer receivers hear, so on a weekday, or far from a gliderport, there may be little.
OGN's device database holds each owner's choices: some aircraft are never shown, and some only by their address.
Data: Open Glider Network, under the Open Database License (ODbL). Device data: OGN Devices Database, under the Open
Data Commons Attribution License (ODC-BY).

## Checking on it

```
airbear status
```

This shows each feed and the dongle it uses, the drone radios, the GPS fix, Bluetooth, which device manages the
receiver, and the history:

```
AirBear receiver 1.13.0 on airbear (192.168.1.20)

  ● ADS-B      active      port 30047, 1 client  dongle 00000001 (detected), SBS on 30003
  ● APRS       active      port 8001  dongle 00000002 (detected), on 144.390 MHz, 12 packets in the last hour
  ● AIS        active      port 5010  waiting for a dongle
  ...
  ● Remote ID  active      port 3411  Bluetooth hci0, Wi-Fi wlan1 on channel 6, 2 drones in the last minute
  ● GPS        active      port 10110  /dev/ttyUSB0 at 4800 baud, fix 33.64070, -84.42770, 27 satellites
  ● Bluetooth  active      advertising as "AirBear Receiver"
  ● Admin      active      port 30100, 1 client  claimed by My iPhone (sudo airbear code shows the code)
  ● History    active      port 30200, 1 client  recording, 1532 sightings, 48210 reports
```

Each job that has no dongle says "waiting for a dongle".

Other commands:

- `airbear logs` shows what the receiver does as it happens.
- `airbear version` shows the installed version.
- `airbear help` lists all the commands.

## Changing settings

- **Dongle jobs, frequencies and regions.** Change them on the receiver's page in Sources, or with
  `sudo airbear setup` on the Pi. Setup also chooses the Wi-Fi adapter for drones.
- **Location.** Without a GPS, the receiver's location is `LATITUDE` and `LONGITUDE` in `/etc/airbear/airbear.conf`.
  After a location is set, `sudo airbear setup` no longer asks for it, so edit the file to change it.
- **Everything else** is in `/etc/airbear/airbear.conf`. Each setting has a comment that explains it. For example:

| Setting | What it does |
|---|---|
| `BLUETOOTH_NAME` | The name the app sees over Bluetooth. |
| `ALLOW_SHUTDOWN` | `no` stops the app from restarting or switching off the receiver. Anyone in Bluetooth range can ask, so set `no` if that matters where the receiver is. |
| `GPS_DEVICE` | `auto` finds a USB GPS, a device path such as `/dev/ttyUSB0` chooses one, and `none` switches the GPS off. |
| `RID_WIFI_DEVICE`, `RID_WIFI_CHANNELS` | The Wi-Fi adapter and channels for drones. |
| `ACARS_FREQUENCIES`, `VDL2_FREQUENCIES`, `ACARS_GAIN`, `VDL2_GAIN` | The channels and gains for aircraft messages. |
| `SONDE_FREQUENCIES` | The balloon frequencies, or `scan`. |
| `SONDEHUB_CALLSIGN` | Empty at first, which shares nothing. A callsign shares the balloons that your receiver hears, and its location, with sondehub.org. |
| `SONDE_BIAS_TEE` | `yes` powers an amplifier on the balloon antenna. |
| `DMR_GAIN` | `auto`, or a fixed gain in dB. |
| `DMR_VOICE` | `no` stops the receiver from decoding DMR voice. |
| `SPECTRUM_CENTER`, `SPECTRUM_GAIN`, `SPECTRUM_MODE` | Where the spectrum window starts, its gain and its demodulator. |

After you edit the file, run `sudo airbear restart`.

## Updating

Run the install command again. Your settings stay as they are.

## Uninstalling

If remote access is on, tap **Disconnect Receiver Account** in the app first. Then run:

```
sudo apt purge airbear-receiver
sudo apt autoremove
```

The first command removes AirBear: its services, settings and files, the history, the admin code, and the user it runs
as. The second command removes the radio software that AirBear installed, unless something else on the Pi uses it.

## What it installs

- **One package,** `airbear-receiver`, and the radio software and libraries it needs from Raspberry Pi OS, such as
  rtl-sdr, SoapySDR, Direwolf and sox. AirBear changes nothing else on the Pi, with two exceptions:
  - If another ADS-B or UAT decoder (readsb, dump1090 or dump978) runs, AirBear switches it off, because it would hold
    the same dongle. Uninstalling AirBear switches it back on.
  - If you give AirBear a Wi-Fi adapter for drones, AirBear tells NetworkManager to leave that adapter alone. Purging
    AirBear removes that setting.
- **Services** for each job, GPS, Bluetooth, history, remote access, and the management service that the app uses.
  They run as their own `airbear` user, never as root. A small part of AirBear does the few things that need root:
  it changes settings, restarts the radio services, and restarts or switches off the Pi. It checks each request
  against a fixed list first. The drone service adds a listening interface, `airbear0`, to the USB Wi-Fi adapter
  while it runs. It has two network permissions and nothing more.
- **Bluetooth** as *AirBear Receiver*. Over Bluetooth, the app can read the feeds and manage the receiver, as it can on the
  network.

### Network ports

| Port | What it serves |
|---|---|
| 30047 | Aircraft, as readsb JSON (what the app reads) |
| 30003 | Aircraft, as SBS (for other apps) |
| 30002, 30005 | Raw and Beast aircraft data, for other ADS-B tools |
| 8001 | APRS (KISS) |
| 5010 | Ships (NMEA) |
| 15550, 15555 | ACARS and VDL2 (acarsdec's and dumpvdl2's JSON, which ACARS Hub and acars_router can also read) |
| 30979, 30978 | UAT (dump978 JSON), and raw UAT frames, which the app reads for FIS-B |
| 4030 | Weather balloons (JSON) |
| 4410, 4411 | DMR radios, and their calls' voice (JSON) |
| 4420, 4421 | Spectrum, and its audio |
| 3411 | Drones (JSON) |
| 10110 | GPS (NMEA) |
| 30100 | Management. Anyone can see how the receiver is doing. Changes need the admin code. |
| 30200 | History |

These ports listen on every network the Pi is on. The data feeds are read-only. Port 4420 also takes tuning and gain
commands. Port 30200 also takes history settings and **Delete All History**. Neither port asks for the admin code, so
keep the receiver on a network you trust.

The balloon decoder's own web page is on the Pi only, at 127.0.0.1:5000.

### What leaves the Pi

Nothing that the receiver hears leaves the Pi, with two exceptions that you choose:

- **Remote access.** The feeds go encrypted, only to the devices you authorize. AirBear's remote access service sees
  the receiver's identity and the devices you authorize, but not the feeds.
- **SondeHub.** With `SONDEHUB_CALLSIGN` set, the receiver shares the balloons it hears, and its location, with
  sondehub.org.

AIS-catcher's sharing with the aiscatcher.org community is switched off. The ACARS and VDL2 decoders feed only the
app, not Airframes or any other site.

DMR voice: the DMR service keeps calls' voice in memory for an hour. The history also keeps it, for 7 days at first.
`DMR_VOICE=no` in `/etc/airbear/airbear.conf` turns voice off.

## If something's not right

- **"waiting for a dongle"**: check that the dongle is plugged in. `lsusb` lists what the Pi sees.
- **No aircraft**: check that the 1090 MHz antenna is on the aircraft dongle. **Listen for Antennas** on the
  receiver's page in Sources (or `sudo airbear setup`) listens on each dongle and tells you which one hears aircraft.
  If it is not the one you expected, the antennas may be on the wrong dongles.
- **Aircraft show only altitude and speed**: the app is reading SBS. This happens with a receiver that is not up to
  date, or with another program's ADS-B decoder. Run the install command again. For your own readsb, add
  `--net-json-port 30047` to `NET_OPTIONS` in `/etc/default/readsb`. In this case, Sources says "Receiving (SBS)".
- **Few APRS stations**: that is normal away from cities and highways. Some places hear one every few minutes, and
  others one an hour.
- **No ships**: AIS is line of sight over water. Inland, away from commercial waterways, there is nothing to hear.
  Near a port, a ship every second or two is normal. Check that the marine VHF antenna is on the AIS dongle.
  `airbear status` says which dongle each feed uses.
- **No UAT aircraft**: outside the United States that is normal, because nothing transmits on 978 MHz there. In the US,
  `airbear logs` shows what dump978-fa does. Near an FAA ground station, the receiver hears an uplink every second,
  even with no aircraft near. So a silent dongle means a problem with the antenna or the dongle (check that it has no
  1090 MHz filter), or a receiver that is too low or too far from a ground station. Light aircraft fly by day, so
  try a weekend afternoon.
- **No FIS-B weather**: FIS-B comes in the ground station uplinks. If dump978-fa hears none (`airbear logs`), no station
  is in range. The Weather panel says how many stations it hears and when the last uplink came. Each station sends
  what is near it: METARs and NEXRAD for a few hundred miles, and national products less often.
- **No drones**: drones broadcast only while they are switched on, and Bluetooth reaches a few hundred feet at best.
  DJI drones broadcast over Wi-Fi, which needs the USB adapter. `airbear status` says whether it found one. "only (no
  monitor-mode Wi-Fi adapter)" means it did not.
- **No messages**: check that the airband antenna is on the ACARS or VDL2 dongle. `airbear status` says which dongle
  each uses and how many messages it heard in the last minute. Far from an airport, an hour can pass between them.
  Near an airport, too much gain overloads the dongle, which shows as few messages, many with corrected errors. Lower
  `ACARS_GAIN` or `VDL2_GAIN` in `/etc/airbear/airbear.conf` (to 30, for example) and run `sudo airbear restart`. In
  Europe, choose Europe as your region for aircraft messages, because its channels differ from North America's.
- **No balloons**: they fly only around 00:00 and 12:00 UTC, and only within a few hundred miles of a launch site.
  [sondehub.org](https://sondehub.org) shows the sites and what is in the air now. `airbear status` says whether the
  receiver scans, watches a frequency, decodes a balloon, or waits because the dongle needs a serial number of its
  own (Set Up Dongles or `sudo airbear setup` gives it one). The receiver hears a balloon best when it is high, so it
  often misses the first and last few minutes of a flight.
- **No DMR radios**: the receiver hears DMR only when someone transmits on that frequency, so a quiet hour is normal.
  `airbear status` says what it heard and when. DMR needs a TCXO dongle. With any other dongle, `airbear status`
  says "needs a TCXO dongle", the app says "DMR Needs a Dongle with a TCXO", and the receiver may hear nothing.
- **DMR clipping**: a radio near the receiver is too strong for the gain. With `DMR_GAIN=auto`, the receiver lowers
  the gain between transmissions, but not below 8 dB. If the radio is right beside the antenna, or the gain is fixed,
  choose a lower gain (3 dB) on the dongle's page in Sources or in `/etc/airbear/airbear.conf`. Keep a handheld on high
  power several meters from the receive antenna.
- **A DMR call but no voice**: an encrypted call has no voice. `airbear status` says "voice off" when `DMR_VOICE=no`.
- **No spectrum**: the picture is only what that dongle's antenna hears. A 1090 MHz antenna on the FM broadcast band,
  or an FM filter in front of an airband window, shows an empty trace. Use an antenna for the band. `airbear status`
  shows the center frequency, the span, the mode and whether the squelch is open.
- **The app says another device manages the receiver**: tap **Enter Admin Code** and type the code. The device that
  set up the receiver shows it on the receiver's page, and `sudo airbear code` shows it on the Pi.
  `sudo airbear code --reset` makes a new code, and the next copy of AirBear to connect claims the receiver.
- **The app says to update the receiver to manage its dongles**: run the install command again.
- **"this needs the 64-bit Raspberry Pi OS"**: write the card again with the 64-bit version.
- **The app doesn't find the receiver by Bluetooth**: move closer, and check that `airbear status` says it is
  advertising.

## Open source

The receiver includes these programs. `/usr/share/doc/airbear-receiver/copyright` on the Pi gives each one's license
in full.

| Program | What it does | License |
|---|---|---|
| [readsb](https://github.com/wiedehopf/readsb) | ADS-B decoder | GPL 3 |
| [AIS-catcher](https://github.com/jvde-github/AIS-catcher) | AIS decoder | GPL 3 |
| [dump978-fa](https://github.com/flightaware/dump978) | UAT decoder | BSD 2-clause, with a Reed-Solomon library under the LGPL 2 |
| [radiosonde_auto_rx](https://github.com/projecthorus/radiosonde_auto_rx) | Weather balloon decoder, with a small AirBear change so that every field reaches the app | GPL 3, with LGPL 2.1 parts |
| [acarsdec](https://github.com/f00b4r0/acarsdec) | ACARS decoder | GPL 2 |
| [dumpvdl2](https://github.com/szpajder/dumpvdl2) | VDL2 decoder | GPL 3, with LGPL parts |
| [libacars](https://github.com/szpajder/libacars) | Message library for acarsdec and dumpvdl2 | MIT |
| [dsd-neo](https://github.com/arancormonk/dsd-neo) | DMR decoder | GPL 3, with older ISC and MIT parts, and some parts whose terms its authors record as unresolved. The author of its EDACS code asks for his written permission for commercial use. |
| [mbelib-neo](https://github.com/arancormonk/mbelib-neo) | dsd-neo's vocoder library | GPL 2, with older ISC and BSD-like parts, and some ETSI tables whose terms its authors record as unresolved |
| PFFFT | FFT library that dsd-neo builds in | BSD-like (FFTPACK) |
| TETRA_crypto (Midnight Blue) | Library that dsd-neo builds in | Apache 2.0 |
| airbear-pan | AirBear's spectrum program | MIT |
| airbear-remote | AirBear's remote access program. It includes Tailscale, wireguard-go, gVisor and Go libraries, under BSD, MIT and Apache 2.0 licenses (`/usr/share/doc/airbear-receiver/remote-licenses.txt`). | MIT |

The source code, AirBear's changes, and the scripts that build each program are published beside the receiver
package:

- Source:
  [readsb-3.16.17.tar.gz](https://acgao.com/content/files/airbear/dist/readsb-3.16.17.tar.gz),
  [AIS-catcher-0.70.tar.gz](https://acgao.com/content/files/airbear/dist/AIS-catcher-0.70.tar.gz),
  [dump978-fa-11.1.tar.gz](https://acgao.com/content/files/airbear/dist/dump978-fa-11.1.tar.gz),
  [radiosonde_auto_rx-1.9.0.tar.gz](https://acgao.com/content/files/airbear/dist/radiosonde_auto_rx-1.9.0.tar.gz),
  [acarsdec-4.6.tar.gz](https://acgao.com/content/files/airbear/dist/acarsdec-4.6.tar.gz),
  [dumpvdl2-2.7.0.tar.gz](https://acgao.com/content/files/airbear/dist/dumpvdl2-2.7.0.tar.gz),
  [libacars-2.2.1.tar.gz](https://acgao.com/content/files/airbear/dist/libacars-2.2.1.tar.gz),
  [dsd-neo-2.11.4.tar.gz](https://acgao.com/content/files/airbear/dist/dsd-neo-2.11.4.tar.gz),
  [mbelib-neo-2.6.2-source.tar.gz](https://acgao.com/content/files/airbear/dist/mbelib-neo-2.6.2-source.tar.gz),
  [pffft-77a7ecda1f58f041168636c99be3e6e968d984d7.tar.gz](https://acgao.com/content/files/airbear/dist/pffft-77a7ecda1f58f041168636c99be3e6e968d984d7.tar.gz),
  [TETRA_crypto-defed030f6155ac70ff5d8bea97b348cb92ee1f6.tar.gz](https://acgao.com/content/files/airbear/dist/TETRA_crypto-defed030f6155ac70ff5d8bea97b348cb92ee1f6.tar.gz),
  [airbear-pan.c](https://acgao.com/content/files/airbear/dist/airbear-pan.c) and
  [airbear-remote-source.tar.xz](https://acgao.com/content/files/airbear/dist/airbear-remote-source.tar.xz).
- AirBear's changes:
  [dump978-std-regex.patch](https://acgao.com/content/files/airbear/dist/dump978-std-regex.patch),
  [auto_rx-airbear.patch](https://acgao.com/content/files/airbear/dist/auto_rx-airbear.patch) and
  [dsd-neo-static-mbelib.patch](https://acgao.com/content/files/airbear/dist/dsd-neo-static-mbelib.patch).
- Build scripts:
  [build-readsb.sh](https://acgao.com/content/files/airbear/dist/build-readsb.sh),
  [build-aiscatcher.sh](https://acgao.com/content/files/airbear/dist/build-aiscatcher.sh),
  [build-dump978.sh](https://acgao.com/content/files/airbear/dist/build-dump978.sh),
  [build-autorx.sh](https://acgao.com/content/files/airbear/dist/build-autorx.sh),
  [build-acarsdec.sh](https://acgao.com/content/files/airbear/dist/build-acarsdec.sh),
  [build-dumpvdl2.sh](https://acgao.com/content/files/airbear/dist/build-dumpvdl2.sh),
  [build-libacars.sh](https://acgao.com/content/files/airbear/dist/build-libacars.sh),
  [build-dsd-neo.sh](https://acgao.com/content/files/airbear/dist/build-dsd-neo.sh),
  [build-mbelib-neo.sh](https://acgao.com/content/files/airbear/dist/build-mbelib-neo.sh) and
  [build-pan.sh](https://acgao.com/content/files/airbear/dist/build-pan.sh).

## Support

If you have questions about AirBear, contact us at help@acgao.com.
