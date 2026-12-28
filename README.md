# BTicino Doorbell for Apple Home

A Home Assistant integration that shows a BTicino Classe 300X/100X door station in the
Apple Home app as a video doorbell: ring with picture, live video, sound in **both**
directions, door unlock and, if you want, recording with HomeKit Secure Video.

Home Assistant's own HomeKit Bridge can show the camera, but does not carry your voice back
to the street. This integration adds that. It runs inside Home Assistant: no Homebridge.

> **Status: young.** It works in one real home, listed under [Tested](#tested). Reports from
> other installations are welcome in [Issues](https://github.com/ebenasques/ha-bticino-homekit/issues).

- [What you need](#what-you-need)
- [Step by step](#step-by-step)
- [Recording and face recognition](#recording-and-face-recognition-optional)
- [How it behaves](#how-it-behaves)
- [If something does not work](#if-something-does-not-work)
- [Update and removal](#update-and-removal)

## What you need

- **Home Assistant 2026.12 or later**, on the same network as the iPhone.
- **The [BTicino C300X/C100X](https://github.com/memphi2/ha-bticino-c300x) integration** with
  its device agent, already working. That project is not mine. It needs SSH access on the
  station, which a station does not have from the factory: read its set-up guide and its
  warnings first. The station used for the tests below runs the official firmware 1.7.19,
  **modified to allow SSH**. Loading a modified firmware is at your own risk and can leave the
  station unusable. This project does not provide firmware or explain how to modify it.
- **A home hub** (HomePod or Apple TV) to use it away from home. Recording also needs iCloud+.

## Step by step

### 1. Get the base integration working

Follow the [Classe 300X](https://github.com/memphi2/ha-bticino-c300x/blob/main/docs/classe-300x/1-setup.md)
or [Classe 100X](https://github.com/memphi2/ha-bticino-c300x/blob/main/docs/classe-100x/1-setup.md)
guide. Before going on, check in Home Assistant that you can see and hear a real call.

If you also want the manufacturer's app to keep ringing, open that integration's
**Configure > Calls and forwarding** and turn on **Also ring Home Assistant when forwarding to
the smartphone**. Without it, in that mode, you can watch a call from Home but not answer it.

### 2. Install this integration

**From the Marketplace:**

1. Open **Settings > Marketplace** and choose **Add from link**.
2. Enter `ebenasques/ha-bticino-homekit` and add it. Home Assistant asks you to connect a
   GitHub account if you have not done so.
3. Open its page and choose **Install**. Restart Home Assistant if it asks you to.

**By hand:** copy the folder `custom_components/bticino_homekit` of the
[latest release](https://github.com/ebenasques/ha-bticino-homekit/releases/latest) into the
`custom_components` folder of your configuration and restart Home Assistant.

### 3. Add the doorbell

1. Go to **Settings > Devices & services > Add integration** and choose
   **BTicino Doorbell for Apple Home**.
2. Fill in the form:

| Field | What to choose |
|---|---|
| **Name** | The name in the Home app, for example "Front door". |
| **Doors** | The doors that appear as locks. None is chosen for you. Anyone in your Apple home who may control accessories can open them. |
| **When to answer a call** | **When I speak** (default): opening the picture only watches. **When I open the picture**: answers at once. |
| **Microphone volume** | `1`. Raise it if visitors hear you too softly. |
| **Record rings for HomeKit Secure Video** | **Off** to begin with. See [below](#recording-and-face-recognition-optional). |

All but the name can be changed later under **Configure**.

### 4. Pair it with the Home app

1. Home Assistant shows a notification with the pairing code.
2. On the iPhone: **Home > + > Add Accessory > More options**, choose the doorbell and enter
   the code. The Home app warns that the accessory is not certified: that is expected.
3. Put it in a room and finish.

Until it is paired, Home Assistant may offer the doorbell as a discovered "HomeKit Device".
Ignore that card: accepting it would pair the doorbell with Home Assistant itself.

### 5. Turn on notifications and chimes

- **iPhone:** in the Home app, open the camera's settings and turn on its notifications. Each
  person does this on their own iPhone.
- **HomePod:** check in the Home app that it may chime for doorbells.

### 6. Test it

Have someone ring at the street and check, in this order: the notification with its picture,
the live video, that you hear each other, and the door.

If the lock is hard to find in the camera's view, open the accessory's settings in the Home app
and show the camera and the lock as separate tiles.

## Recording and face recognition (optional)

Needs a home hub and iCloud+. The number of cameras depends on your iCloud+ plan.

1. In Home Assistant, open this integration's **Configure** and set **Record rings for HomeKit
   Secure Video** to **As the station sends it**.
2. In the Home app, open the camera's recording options and allow streaming **and** recording,
   both for when you are home and for when you are away.
3. For names, turn on **Face Recognition** in the Home app's settings for cameras and doorbells.
   Home uses the people of your Photos library and the faces you name yourself.
4. Ring once and look for the clip in the camera's timeline.

Good to know:

- Only doorbell calls are recorded, until the call ends or for 3 minutes at most. The home hub
  may stop sooner. A recording never switches the camera on, and never answers.
- Watching and answering go first: a recording shares the connection of an open view and
  gives its own up as soon as someone watches or answers. If the call is answered elsewhere,
  on the station or in the manufacturer's app, the recording ends.
- Try **Converted** only if the Home app shows no recordings: it makes the computer that runs
  Home Assistant encode video during a call.
- With recording on, the Home app can also turn the camera off, by hand or when you are home or
  away. Then there is no picture and no answering from Home, and turning it off during a call
  answered from Home hangs up. The bell and the locks keep working.
- Sound is recorded only if the Home app is set to, and only while a call answered from Home
  is open. The rest is silent.
- **Names are Apple's work and may not come.** Home needs a clear face. With strong light behind
  the visitor it may say "could be" someone, or nothing. In our tests a HomePod chimed but did
  not yet say a name.
- You may be responsible for telling people that they are recorded. Check your local rules.

## How it behaves

- **Answering:** by default, opening the picture of a ringing call only watches. The call is
  answered when you speak.
- **Hanging up:** closing the picture hangs up only a call that was answered from it.
- **Door:** one order per tap. It is never repeated, even after an error, because the door
  may have opened. The lock shows as closed again after 5 seconds; it does not know whether
  the door is really closed.
- **Load:** video is passed on without converting it. Only sound is converted, and only
  while someone is watching.
- **Picture in the notification:** taken from the first image of the call, so that it does not
  hold the notification up. If there is none within 2.5 seconds, a neutral picture is sent,
  never the last visitor.

## If something does not work

| What you see | What to do |
|---|---|
| "No door station found" when adding it | Set up the BTicino C300X/C100X integration first, with video on. |
| The Home app does not find the doorbell | The iPhone and Home Assistant must be on the same network, and Home Assistant in a container needs host networking. Check that no firewall blocks it. |
| The pairing code is gone | Reload the integration: the notification returns while nobody is paired. |
| You can watch but not answer | Turn on **Also ring Home Assistant when forwarding to the smartphone** (step 1). |
| No picture away from home | Check that the home hub is connected in the Home app. |
| No recordings | Check that the camera is set to stream and record, ring again, and download the diagnostics. |

**Diagnostics:** **Settings > Devices & services > BTicino Doorbell for Apple Home >** menu
**> Download diagnostics**. The part written by this integration has no pictures, keys or
pairing codes, but Home Assistant adds details of your system: read the file before you attach
it to an [issue](https://github.com/ebenasques/ha-bticino-homekit/issues).

## Update and removal

- **Update:** install the new version from the Marketplace, or replace the folder, and restart.
  The pairing stays.
- **Removal:** remove the accessory in the Home app, delete the integration in Home Assistant,
  then uninstall it from the Marketplace or delete the folder. Deleting the integration forgets
  the pairing. Nothing is installed on the station by this integration.

## Tested

| Model | State |
|---|---|
| Classe 300X (official firmware 1.7.19 modified to allow SSH, device agent 4.0.1) | Works in one home |
| Classe 100X | Not tested |

In that home, with Home Assistant 2026.12.2, an iPhone and a HomePod: notification with the
visitor's picture in about 3 seconds, sound both ways, door unlock and recording **As the
station sends it**. **Converted** is only tested with a simulated home hub.

## Development

`tests/run.sh python3` runs the tests. They need `HAP-python`, `pylibsrtp`,
libopus and FFmpeg. Developed with AI assistance (Claude).

## Notice

A personal project, without warranty (Apache-2.0). Not related to or endorsed by BTicino,
Legrand, Netatmo or Apple. Do not rely on it as your only way to hear the bell or open the door.
