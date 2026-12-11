# Context: AirBear

<img src="assets/airbear-icon.webp" alt="AirBear app icon" width="96" align="right">

**Track aircraft and amateur radio traffic, even offline.**

[AirBear](https://airbear.acgao.com/) is a free app for Mac, iPhone, iPad, and Apple Vision Pro.
It puts aircraft broadcasts (ADS-B), amateur radio traffic (APRS), and GPS positions from your own receiver on a built-in offline map.

This repository is AirBear's public issue tracker. Use it to report bugs, request features, and follow known issues.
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
