# Context: AirBear

<img src="assets/airbear-icon.webp" alt="AirBear app icon" width="96" align="right">

**Track aircraft and amateur radio traffic, even offline.**

[AirBear](https://airbear.acgao.com/) is a free app for Mac, iPhone, iPad, and Apple Vision Pro.
It puts aircraft broadcasts (ADS-B), amateur radio traffic (APRS), and GPS positions from your own receiver on a built-in offline map.

This repository is AirBear's public issue tracker, and the home of the [Raspberry Pi receiver's source code](#receiver-source-code).
Use it to report bugs, request features, and follow known issues. The app's source code is not here.
For questions, setup help, and conversation with other users, use the [AirBear forum](https://forum.acgao.com/forums/airbear).

**[Visit the AirBear website](https://airbear.acgao.com/) · [Join the forum](https://forum.acgao.com/forums/airbear) · [Browse issues](https://github.com/acgao-tech/AirBear/issues) · [Report an issue](https://github.com/acgao-tech/AirBear/issues/new)**

![AirBear on Mac showing aircraft trails, radio stations, and a selected flight with altitude, speed, heading, and messages.](assets/airspace.webp)

## What AirBear does

AirBear turns data from your receiver into a live view of nearby traffic.

- **Follow aircraft.** Select a flight to see its altitude, speed, heading, distance, and trail.
- **Explore amateur radio traffic.** View APRS stations, vehicles, weather stations, and balloons alongside aircraft.
- **Keep the map offline.** Built-in borders, roads, airports, runways, and taxiways work without internet access.
- **Review earlier traffic.** Use history and replay to follow past activity on the map.
- **Connect to your equipment.** Use your local network or Bluetooth to receive data from a compatible receiver.

## Screenshots

These screenshots show AirBear's iPhone view and history replay on Mac.

<img src="assets/mobile.webp" alt="AirBear on iPhone showing a selected aircraft and its flight details." width="300">

![AirBear history on Mac showing recorded sightings, aircraft trails, and replay controls.](assets/history.webp)

The app icon and screenshots come from the [official AirBear website](https://airbear.acgao.com/).

## Get AirBear

AirBear is free; receiver hardware is separate.

- [Get AirBear on the App Store](https://apps.apple.com/us/app/airbear-offline-map-track/id6756783555).
- [Download AirBear for Mac](https://acgao.com/content/files/airbear/downloads/AirBear-Latest.zip).
- [Join the TestFlight beta](https://testflight.apple.com/join/9yvANXDH).
- [Read articles and release notes](https://acgao.com/tag/airbear/).

A typical receiver uses a Raspberry Pi, an RTL-SDR USB dongle, and a suitable antenna.
AirBear accepts aircraft data from dump1090 or readsb through an SBS feed, usually on TCP port 30003.
For APRS, it accepts a Dire Wolf KISS feed, usually on TCP port 8001.
The [receiver setup guide](https://acgao.com/airbear-setup/) explains how to connect your equipment.

## Receiver source code

The AirBear receiver turns a Raspberry Pi with RTL-SDR dongles into a receiver for the app.
Most people only need the installer, on 64-bit Raspberry Pi OS 12 or 13:

```sh
curl -fsSL https://acgao.com/content/files/airbear/dist/install.sh | sudo sh
```

| Folder | Contents |
|---|---|
| [`receiver/`](receiver/) | The current receiver. Start with its [README](receiver/README.md) to build or test it, or the [setup guide](receiver/Setup-Guide.md) to use it. |
| [`receiver/root/`](receiver/root/) | AirBear's services and settings, laid out as they are installed. |
| [`receiver/decoder/`](receiver/decoder/) | The open-source decoders: their source archives, AirBear's patches, the build scripts, and the builds for 64-bit Raspberry Pi. |
| [`receiver/pan/`](receiver/pan/) | The program behind the spectrum view. |
| [`receiver/remote/`](receiver/remote/) | The remote access service. |
| [`receiver/debian/changelog`](receiver/debian/changelog) | What changed in each version. |

To build the package, run `receiver/build.py`. It needs Python 3 and Go, on a Mac or Linux.

The `receiver` folder is copied from AirBear's main repository, so please suggest changes in an issue.
Some tests and recordings are left out because they reveal a private location. Tests that need a missing recording skip themselves.
Comments that mention `Docs/` refer to design notes that are not published.

### Licenses

AirBear's own receiver code is under the [MIT License](receiver/LICENSE). That includes version 1.13.0, which was published before the license was chosen.

The decoders are the work of their own authors and keep their own licenses, and so do AirBear's patches to them.
They include readsb, AIS-catcher, dump978, radiosonde_auto_rx, acarsdec, dumpvdl2 and dsd-neo.
The [copyright file](receiver/root/usr/share/doc/airbear-receiver/copyright) gives the license of each part.

## Ask a question

The [AirBear forum](https://forum.acgao.com/forums/airbear) is the place for questions, receiver setup help, and feedback.
Post there if you are not sure whether a problem is a bug.

## Report a bug or request a feature

[Search existing issues](https://github.com/acgao-tech/AirBear/issues) first, then [open a new issue](https://github.com/acgao-tech/AirBear/issues/new) if needed.

For a bug report, include:

- Your AirBear version, device model, and operating system version.
- The steps to reproduce the problem, what you expected, and what happened.
- Your receiver, decoder, and connection type, if the problem involves incoming data.
- Screenshots or relevant logs that help explain the problem.

For a feature request, describe what you want to do and how the feature would help.
Issues and attachments are public. Remove personal information before posting.
