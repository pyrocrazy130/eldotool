# Acuity Brands "Gotham" drivers

Some eldoLED POWERdrive drivers sold surplus are Acuity Brands branded. Over RDM they report:

- Manufacturer: `Acuity Brands`, model label `Gotham`
- RDM manufacturer ID `0x026F` (not eldoLED's `0x646F`), device model ID `0x2014`
- Firmware 18.11, same 0xD0 extended register layout as the eldoLED drivers

Tested on two units on 2026-12-29. Factory state seen:

- DMX footprint 1, start address 1
- Fail mode "Retain last value", power scaling 0, scene 2 at 51
- Output current about 630 mA

## Channel count

Register `0x0034` low byte is the network channel count (high byte was 0xFF). Writing low byte `4` with the high byte unchanged changed the RDM DEVICE_INFO footprint from 1 to 4 right away, with no power cycle. After that, cloning a 4-channel profile with `--batch --profile` worked and verified.

## Discovery

Older builds only accepted discovery replies with manufacturer ID `0x646F`, and a reply split across two USB reports was missed. Discovery now decodes after the `0xAA` separator, checks the checksum, accepts any manufacturer ID, joins split reports, and retries three times.
