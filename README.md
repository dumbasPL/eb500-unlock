# eb500-unlock

Unlock a Weintek EB500 / MT500 HMI and dump its project over the serial port,
without knowing the upload password.

The tool clears the upload-password fields with the panel's unauthenticated
4-byte flash write, invalidates the project header so the panel rebuilds it at
boot, and reads the project into EasyDownLoad's `.eob` format.

## Tested

| device | software | link |
|---|---|---|
| Weintek MT506 (MT500 series) | EasyBuilder 500 V2.7.4 | FTDI FT232R, 115200 8E1 |

In theory this works on other MT500-family panels (MT505, MT520, ...) running
EB500: the password offsets come from the shared `SystemPara.reg`, and
`sec7_base` / `sec7_size` are read from the panel header, so different
addresses are handled. The header-flag write at `0x0101FE10` is only verified
on the MT506. Treat other models as untested and unlock a spare unit first.

## Warning

`unlock` performs real flash writes. The two password-field writes only clear
bits and are safe; the header invalidating write is forced. The panel rebuilds
the header at boot, and this was verified repeatedly on the MT506, but a failed
rebuild can leave the HMI unbootable. **Power-cycle immediately after
`unlock`.**

The original upload password is overwritten with `0` and cannot be recovered.

## Install

Python 3.8+ and pyserial:

```bash
python3 -m pip install -r requirements.txt
```

On Linux, the user must be in the `dialout` group.

## Wiring

Connect the panel's programming port through an RS-232 / USB-serial adapter.
The protocol is **8E1** (even parity), 115200 by default. If the panel does
not answer, try `--baud 38400`. If `--port` is omitted, the tool auto-selects
an FTDI adapter or the only serial port.

## Usage

```bash
# read-only: show the header and whether a password is required
python3 eb500_unlock.py --port COM5 recon

# clear the password fields and invalidate the header
python3 eb500_unlock.py --port COM5 unlock

# >>> power-cycle the HMI now <<<

python3 eb500_unlock.py --port COM5 recon     # upload password required: no
python3 eb500_unlock.py --port COM5 dump --out old_config
```

`dump` writes `old_config.eob`. Load it in EasyBuilder / EasyDownLoad and
download it to the replacement panel.

If the header step is skipped with `--no-header-reset`, the panel will still
ask for password `0` after the reboot:

```bash
python3 eb500_unlock.py --port COM5 unlock --no-header-reset
# power-cycle
python3 eb500_unlock.py --port COM5 dump --password 0 --out old_config
```

If the password is already known and unlocking is not wanted:

```bash
python3 eb500_unlock.py --port COM5 dump --password 1234567 --out old_config
```

## `.eob` layout

`uint32 sec6_size`, `uint32 sec7_size`, section 6, section 7. Section 6 holds
the project data; section 7 is the system-parameter block (the upload password
is at offset 116).

## Protocol notes

- Frames start with `60 71 17 06`; block reads use `A2`, 16-bit length,
  32-bit address.
- Flash writes use `A1` plus a type-2 data frame. They are accepted without
  authentication and can only clear bits; setting bits returns `0xF5`.
- The `0x04` "jump to application" frame is not sent. It makes the panel stop
  answering until it is power-cycled.

## License

0BSD (Zero-Clause BSD). See [LICENSE](LICENSE).

## Slop disclaimer

This whole repo, including the research and reverse engineering was done by an AI agent. Proceed with caution.