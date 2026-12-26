# BTicino Doorbell for Apple Home

A Home Assistant integration that shows a BTicino Classe 300X/100X door station in the
Apple Home app as a video doorbell: ring with picture, live video, sound in **both**
directions and door unlock.

> **Status: in development.** Tested with a simulated door station and a simulated iPhone.
> It installs and starts in Home Assistant 2026.12. Not yet tested with a real iPhone or a
> real call.

Home Assistant's own HomeKit Bridge can show the camera, but does not carry your voice back
to the street. This integration adds that. It runs inside Home Assistant: no Homebridge.

## What you need

- Home Assistant 2026.12 or later, on the same network as the iPhone.
- The [BTicino C300X/C100X](https://github.com/memphi2/ha-bticino-c300x) integration with its
  device agent, already working. This integration only talks to that one.
- To answer calls from Home while the manufacturer's app keeps ringing: in that integration,
  **Configure > Calls and forwarding > Also ring Home Assistant when forwarding to the
  smartphone**. Without it you can watch a call, but not answer it.
- For watching away from home: a home hub (Apple TV or HomePod).

## Set-up

1. Copy `custom_components/bticino_homekit` to the `custom_components` folder of your
   configuration (or add this repository to HACS as a custom repository) and restart.
2. **Settings > Devices & services > Add integration > BTicino Doorbell for Apple Home**.
3. Choose which doors appear as locks. None is chosen for you.
4. A notification shows the pairing code. In the Home app: Add Accessory, More options.

Until it is paired, Home Assistant may offer the doorbell as a discovered "HomeKit Device".
Ignore that card.

## How it behaves

- **Answering:** by default, opening the picture of a ringing call only watches. The call is
  answered when you speak. You can choose to answer on opening instead.
- **Hanging up:** closing the picture hangs up only a call that was answered from it.
- **Door:** one order per tap. It is never repeated, even after an error, because the door
  may have opened. The lock shows as closed again after 5 seconds; it does not know whether
  the door is really closed.
- **Load:** video is passed on without converting it. Only sound is converted, and only
  while someone is watching.
- No HomeKit Secure Video recording.

## Models

| Model | State |
|---|---|
| Classe 300X | In test |
| Classe 100X | Not tested |

## Development

`tests/run.sh python3` runs the tests. They need `HAP-python`, `pylibsrtp` and libopus.

## Notice

A personal project, without warranty (Apache-2.0). Not related to or endorsed by BTicino,
Legrand, Netatmo or Apple. Do not rely on it as your only way to hear the bell or open the door.
