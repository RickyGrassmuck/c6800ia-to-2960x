# Observed behaviour (what the script's expectations are based on)

These notes come from the full console transcript of converting a C6800IA-48FPDR (V03) from
`c6800ia-universalk9-mz.152-4t.E1` to `c2960x-universalk9-mz.152-7.E14`.

## Hardware

- **Model and IOS identity.** The C6800IA-48FPDR is 2960-X hardware. IOS shows the model as `C6800IA-48FPDR`,
  treats it as a 2960-XR (licence module `c2960xr_iplite`), and reports "No valid license found" for IP Lite.
  Layer 2 is fully functional.
- **Firmware compatibility.** The board IDs in the C6800IA image's `info` file match the 2960-X E14 tar's, so
  `archive download-sw` accepts the 2960-X tar.
- **Ports.**
  - Gi1/0/1-48 (the 1 is the stack member number; see below): PoE+, 30 W each.
  - Te1/0/1-2: SFP+. `show version` says "4 TenGigE", but that's an internal count; there are 2 physical
    10G ports.
  - Fa0 is the MGMT port.
- **PSUs and stacking.** 2 x PWR-C2-1025WAC give a 740 W PoE budget. The C2960X-STACK (FlexStack-Plus)
  module is recognised.
- **Stack member number.** A switch can keep the member number it had in the Instant Access fabric, so
  it may come up as switch 2 or higher: ports `Gi2/0/1-48`, PSUs `2A`/`2B`, module `2` in
  `show power inline`. A factory reset keeps the number; `switch 2 renumber 1` and a reload changes it.
- **Flash contents vary.** Some switches also have files such as `express_setup.debug`; the script leaves
  files it doesn't know alone.
- **Fans.** The fans are inside the PSUs; there's no fan-speed control. An inserted but unpowered PSU shows
  `No Input Power  Bad  Bad` and `FAN PS-2 is NOT POWERED`, and logs `%HARDWARE-5-FAN_NOT_PRESENT`.

## Boot loader 15.0(2r)EX3 (stock)

- **Entering it.** Hold MODE while connecting power. The output (CPU rev, memory test, `Base ethernet MAC
  Address`, `password-recovery mechanism is enabled`, `USB Console INIT`) stops until MODE is released.
  Then it prints `The system has been interrupted prior to initializing the flash filesystem` and the
  `switch:` prompt.
- **Commands.** `? boot cat copy delete dir flash_init format fsck help memory mkdir more ping rename reset rmdir
  set sleep type unset version`. There is no `mgmt_init` or `tftp_init`, but TFTP works once `IP_ADDR` and
  `DEFAULT_ROUTER` are set.
- **`flash_init`.** Takes about 20 s (an 18 s fsck) and paginates with ` -- MORE --`.
- **`dir`.** `dir flash` fails; it must be `dir flash:`. The listing shows `<date>` instead of dates and ends
  with `NNNNNK bytes available`.
- **TFTP copy.** `copy tftp://...` prints dots and then `File "..." successfully copied to "flash:..."`.
  27 MB took about 9 minutes, limited by flash write speed.
- **Booting.** `boot flash:<bin>` prints `Verifying image` and dots, then a long run of **`@`** (not `#`),
  then `uncompressed and installed, entry point: 0x3000`, then `executing...`.

## First boot of the 2960-X image

1. **Boot loader upgrade.** IOS prints `Checking for Bootloader upgrade..`, then `Upgrading Boot Loader...`,
   `writing boot sectors..`, `Burning parameters into flash parameter block`,
   `Parameters burned into parameter block.` and `The system will now restart`. It restarts by itself.
2. **The restart.** If BOOT isn't set, the old IA image starts after the restart
   (`Cisco IOS Software, C6800IA Software`). It's safe to pull power then. The script sets BOOT before the
   first boot, so the restart comes straight back into the new IOS.
3. **Microcode.** The next 2960-X boot prints `Boot Loader upgrade not needed`, then `Front-end Microcode IMG
   MGR: Programming device 0...` and `Microcode programming complete.` This happens only once.
4. **Start-up.** POST runs, then `Waiting for Stack Master Election`, then `Press RETURN to get started!`.
   The setup dialog only appears after Enter, and PnP discovery (`%PNP-3-PNP_DOMAIN_NAME_NOT_FOUND ... (n/10)`)
   delays it by about 2 minutes.
5. **Setup dialog.** `Would you like to enter the initial configuration dialog? [yes/no]:` takes only yes or
   no. Answer `no`.
6. **Boot loader after upgrade.** It's now `15.2(7r)E`. Later boots take 3-4 minutes and need no MODE.

## IOS

- **Console session.** `enable` is needed before `configure terminal`. Once an enable secret is set, `enable`
  prompts `Password:`. The console idle timeout is 10 minutes.
- **Long commands.** These echo scrolled (`Switch#$...tail`). Pasting long lines at full speed truncated them;
  typing in 16-byte chunks 50 ms apart works.
- **Syslog on the console.** Until `no logging console`, messages such as
  `Mar  1 00:12:34.567: %SYS-5-CONFIG_I: Configured from console by console` arrive at any moment. Each
  starts on a new line but isn't followed by one, so the next output continues on the same line: right
  after a prompt (`Switch#` then the message), inside an echoed command (`...Fan  is not presentshow e`),
  or with the prompt glued to its end (`...changed state to upSwitch#`). Right after boot, PnP and link
  messages come every few seconds. The script ignores message lines when looking for prompts and parsing
  output, and keeps a prompt glued to the end of one.
- **Pagers.** IOS prints ` --More-- ` and, once a key is pressed, erases it with 9 backspaces, 8 spaces and
  9 backspaces. The boot loader's ` -- MORE --` stays on screen. `terminal length 0` is set after each boot.
- **Setup dialog and type-ahead.** An Enter pressed during the PnP wait is kept and consumed by the dialog
  (`% Please answer 'yes' or 'no'.` and the question again). Only the last copy of the question may be
  answered; answering both types `no` at `Switch>`, which IOS looks up as a host name.
- **MGMT port.** `FastEthernet0` is routed with no VRF, and TFTP/archive work over it. The boot loader's
  IP settings don't carry into IOS.
- **`show env all`.** The keyword is `env`; `show environment all` also works.
- **`archive download-sw /overwrite tftp://.../c2960x-universalk9-tar...tar`:**
  1. A full download pass, `[OK - 41574400 bytes]`.
  2. A second pass with `examining image...` and an info dump. The switch aborts this TFTP session on
     purpose; the server logs `Session terminated`.
  3. `extracting ...bin (26798080 bytes)`, followed by **about 13 minutes of console silence**.
  4. About 480 `html/...` lines.
  5. `Installing (renaming): flash:update/... -> flash:/c2960x-...`, then `All software images installed.`
     BOOT is updated automatically.
- **Backing up a directory.** `archive tar /create tftp://<pc>/<name>.tar flash:<dir>/` writes a tar with no
  top-level directory.
- **Flash after conversion and reset.** `c2960x-universalk9-mz.152-7.E14/`, `dc_profile_dir/` and
  `multiple-fs`, with about 80 MB free. `fex-vlan.dat` disappears by itself after the first IOS boot.

## Web Device Manager

- **Blank page after login.** See MANUAL.md section 6.
- **XML Parsing Error.** Firefox logs `XML Parsing Error` for `nls/*.json`, `menu.json` and `dashlets.json`
  because IOS serves them with no Content-Type. It's harmless, as is a 404 for `CiscoSansTTLight.woff`.
- **HTTP exec URLs.** These work with basic auth: `http://<sw>/level/15/exec/-/show/version`.

## Host side

- **NetworkManager.** A pre-existing autoconnect profile for the same adapter took over when the link came up.
  The script's profile uses `autoconnect-priority 100` and is re-activated if the address goes missing.
- **dnsmasq logging.** It logs `sent <file>` only when a transfer ends. IOS `copy` probes and aborts once
  before the real transfer, so `failed sending` lines are normal.
- **Subnet.** Many guides use 192.168.1.x, which clashes with common home LANs. Use a separate subnet.
