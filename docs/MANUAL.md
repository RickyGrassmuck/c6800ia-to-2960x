# Manual conversion: C6800IA → standalone Catalyst 2960-X

These are the steps `c6800-convert` automates, written out for doing them by hand or understanding what
the script does. The commands and output come from a logged conversion of a C6800IA-48FPDR to IOS 15.2(7)E14.

The examples use this setup:

| Thing | Value |
|---|---|
| PC Ethernet port cabled to the switch's **MGMT** port | `10.10.10.1/24` (TFTP server) |
| Switch MGMT port | `10.10.10.2` |
| Firmware | `c2960x-universalk9-tar.152-7.E14.tar` → image `c2960x-universalk9-mz.152-7.E14.bin` |

Pick a subnet your PC doesn't already use. A direct cable keeps your home network out of the picture.

## 0. Prepare the firmware

```bash
md5sum c2960x-universalk9-tar.152-7.E14.tar        # compare with Cisco's MD5
tar xf c2960x-universalk9-tar.152-7.E14.tar c2960x-universalk9-mz.152-7.E14/c2960x-universalk9-mz.152-7.E14.bin
sudo install -d -m 0755 /var/lib/tftpboot/c6800
sudo install -m 0644 c2960x-universalk9-mz.152-7.E14/c2960x-universalk9-mz.152-7.E14.bin \
     c2960x-universalk9-tar.152-7.E14.tar /var/lib/tftpboot/c6800/
```

## 1. PC network and TFTP

```bash
IF=enx00e04c680001          # your adapter: see `ip link`
sudo nmcli con add type ethernet ifname $IF con-name c6800-convert \
     ipv4.method manual ipv4.addresses 10.10.10.1/24 ipv4.never-default yes \
     ipv6.method disabled connection.autoconnect-priority 100
sudo nmcli con up c6800-convert ifname $IF     # "no carrier" is fine while the switch is off

sudo dnsmasq --no-daemon --conf-file=/dev/null --port=0 --interface=$IF --bind-dynamic \
     --enable-tftp --tftp-root=/var/lib/tftpboot/c6800 --log-facility=-
```

Some things to watch for:

- If firewalld or ufw is active, allow the link while you work: `sudo firewall-cmd --zone=trusted
  --change-interface=$IF`, or `sudo ufw allow in on $IF`. Undo it afterwards.
- If another NetworkManager profile also matches the adapter, it can take the adapter when the link comes
  up. Check `ip addr show $IF`, and run `nmcli con up c6800-convert ifname $IF` again if needed.
- `--bind-dynamic` lets dnsmasq start before the adapter has an address.
- dnsmasq's TFTP is read-only. To receive the firmware backup in step 5 you need a TFTP server that accepts
  uploads, for example `c6800conv/tftp_receive.py`. Stop dnsmasq first, because both use port 69.

## 2. Cables and console

- Plug the console cable into the port labelled **CONSOLE**, not MGMT. The two jacks look the same.
- Plug the Ethernet cable from `$IF` into the port labelled **MGMT**.
- Open the console with `picocom -b 9600 /dev/ttyUSB0`, adding `--logfile console.log` if you want a
  transcript. Picocom keys: Ctrl-A Ctrl-X quits.

## 3. Boot loader (MODE button)

1. Unplug all power cords and wait 10 seconds.
2. Hold **MODE** and plug in **one** power cord.
3. Keep holding until the text stops after `USB Console INIT`, then release. The prompt only appears
   once you release the button:

```text
The system has been interrupted prior to initializing the flash filesystem. ...
switch:
```

The stock boot loader in this unit was version **15.0(2r)EX3**. It has no `mgmt_init` command, but TFTP
works once `IP_ADDR` is set.

```text
switch: flash_init                       (~20 s; press Space at " -- MORE --")
switch: dir flash:                       (note: "dir flash" without the colon fails)
switch: set IP_ADDR 10.10.10.2/255.255.255.0
switch: set DEFAULT_ROUTER 10.10.10.1
switch: ping 10.10.10.1                  -> Host 10.10.10.1 is alive.
switch: copy tftp://10.10.10.1/c2960x-universalk9-mz.152-7.E14.bin flash:c2960x-universalk9-mz.152-7.E14.bin
        (dots for ~9 minutes, then: ... successfully copied to "flash:c2960x-...bin")
switch: dir flash:                       (size must be exactly 26798080 for E14)
switch: set BOOT flash:c2960x-universalk9-mz.152-7.E14.bin
switch: boot
```

Set `BOOT` **before** the first boot. If it isn't set, the old Instant Access image starts after the boot
loader upgrade, and fixing that takes a second MODE-button start, then `set BOOT` and `boot`.

## 4. First boot: don't power off

1. `Verifying image` prints dots, then a long run of `@`, then `uncompressed and installed`.
2. IOS starts and **upgrades the boot loader**: `Upgrading Boot Loader...` and `writing boot sectors`, then
   `Parameters burned into parameter block` and `The system will now restart`. **Do not power off.**
   The switch restarts by itself.
3. On the next start, IOS **programs the front-end (PoE/PHY) microcode**: `Front-end Microcode IMG MGR:
   Programming device 0...` until `Microcode programming complete.` **Do not power off.**
4. POST runs, then the stack election, then `Press RETURN to get started!`. Press Enter.
5. PnP discovery can hold back the setup dialog for about 2 minutes. Then
   `Would you like to enter the initial configuration dialog? [yes/no]:` appears. Answer `no`.

```text
Switch> enable
Switch# pnpa service discovery stop
Switch# terminal length 0
Switch# show version            (C2960X Software ... Version 15.2(7)E14; BOOTLDR ... 15.2(7r)E)
Switch# verify /md5 flash:c2960x-universalk9-mz.152-7.E14.bin    (= 2683b766253043b2047ae2bca52b54d6)
```

## 5. Back up and remove the old firmware

```text
Switch# configure terminal
Switch(config)# interface FastEthernet0
Switch(config-if)# ip address 10.10.10.2 255.255.255.0
Switch(config-if)# no shutdown
Switch(config-if)# end
Switch# ping 10.10.10.1
Switch# archive tar /create tftp://10.10.10.1/c6800ia-universalk9-mz.152-4t.E1.tar flash:c6800ia-universalk9-mz.152-4t.E1/
Switch# verify /md5 flash:c6800ia-universalk9-mz.152-4t.E1/c6800ia-universalk9-mz.152-4t.E1.bin
        (compare with the md5 of the .bin inside the backup tar)
Switch# delete /force /recursive flash:c6800ia-universalk9-mz.152-4t.E1
Switch# delete /force flash:fex-vlan.dat          (may already be gone: "%Error ... No such file" is fine)
```

The archive upload needs a TFTP server that accepts uploads (see step 1).

## 6. Web Device Manager (optional, recommended)

```text
Switch# archive download-sw /overwrite tftp://10.10.10.1/c2960x-universalk9-tar.152-7.E14.tar
```

What to expect:

- The tar downloads twice: once to check it, once to install it. The server may log "Session terminated" on
  the second pass, which is normal.
- During `extracting c2960x-...bin (26798080 bytes)` the console is **silent for about 13 minutes** while
  flash is written. Don't interrupt it.
- It finishes with `All software images installed.`, and BOOT now points to
  `flash:/c2960x-universalk9-mz.152-7.E14/c2960x-universalk9-mz.152-7.E14.bin`.

Reload and answer `no` to saving the configuration. Then delete the loose copy:
`delete /force flash:c2960x-universalk9-mz.152-7.E14.bin`.

### Fixing the blank web UI page

After login, the page stays blank. Firefox's console shows:
`TypeError: can't access property "substr", versionInfo.ShowVersion.name.split(...)[2] is undefined`.

The JavaScript gets the port count from the model name with `split('-')[2]`. That expects names like
`WS-C2960X-48FPD-L`, but this model is `C6800IA-48FPDR`.

To fix it:

1. Add a helper to `html/utils/services/commonServices.js` that falls back to the first name part starting
   with two digits.
2. Replace every `versionInfo.ShowVersion.name.split('-')[N]` and `modelNumber.split('-')[N]` with
   `cdModelSeg(..., N)`.

In E14 that touches `utils/services/commonServices.js`, `features/common/stackConf/switchService.js`,
`features/portsMonitor/portsMonitorController.js` and `day0/wizard/StepCtrls/step2Ctrl.js`.
`c6800-convert` builds the patched files from the tar using the rules in
`c6800conv/webui_patches/c6800ia-model-name/`. That patch is tested on 15.2(7)E14 only.

Copy them back without prompts:

```text
Switch(config)# file prompt quiet
Switch# copy tftp://10.10.10.1/webui-patch/utils/services/commonServices.js flash:/c2960x-universalk9-mz.152-7.E14/html/utils/services/commonServices.js
        (repeat for each patched file)
Switch(config)# file prompt alert
```

To log in you need these settings. The web UI must be reached over an interface with an IP (Fa0 or an SVI).

```text
enable secret <pw>
username admin privilege 15 secret <pw>
ip http server
ip http authentication local
```

## 7. Check and test

| Command | Expect |
|---|---|
| `show version` | Version, `System image file`, model, serial |
| `show boot` | BOOT path = the running image |
| `show post` | All `Status Passed` |
| `show env all` | Fans and temperature OK; PSUs OK, or `No Input Power` if a PSU is unplugged |
| `show power inline` | PoE budget (740 W with two 1025 W PSUs) |
| `show interfaces status` | Gi1/0/1-48, Te1/0/1-2 |
| `show inventory` | Chassis, PSUs, FlexStack module |

To test ports:

1. Move the PC cable to a front port.
2. Shut Fa0 (`no ip address`, `shutdown`) and give `interface vlan 1` the IP.
3. Ping the switch. The port forwards after about 30 seconds of spanning tree.
4. Plug in a PoE device. Watch `show power inline` and its DHCP lease, then ping it.
5. Move its port to another VLAN and confirm it's unreachable. Move it back.

## 8. Reset to factory defaults

```text
Switch# delete /force flash:vlan.dat
Switch# delete /force /recursive flash:pnp-info
Switch# delete /force /recursive flash:pnp-tech
Switch# write erase                         ([confirm] -> Enter)
Switch# reload                              (Save? no; [confirm] -> Enter)
```

`vlan.dat` holds the VLANs, which aren't part of startup-config.

Remove the PC setup afterwards with `sudo nmcli con delete c6800-convert`. Stop dnsmasq with Ctrl-C.

## 9. Going back to Instant Access

To undo the conversion, restore from the backup made in step 5 (`c6800-convert --restore` does all of this):

```text
Switch# mkdir flash:c6800ia-universalk9-mz.152-4t.E1
Switch# archive tar /xtract tftp://10.10.10.1/c6800ia-universalk9-mz.152-4t.E1.tar flash:/c6800ia-universalk9-mz.152-4t.E1/
Switch# verify /md5 flash:/c6800ia-universalk9-mz.152-4t.E1/c6800ia-universalk9-mz.152-4t.E1.bin
Switch(config)# boot system flash:/c6800ia-universalk9-mz.152-4t.E1/c6800ia-universalk9-mz.152-4t.E1.bin
Switch# write erase
Switch# reload
```

The upgraded boot loader (15.2(7r)E) stays. The Instant Access image boots with it.
