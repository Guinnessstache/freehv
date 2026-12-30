# FreeHV

**An open-source, self-hostable KVM hypervisor manager — a free alternative to VMware ESXi/vSphere.**

Create virtual machines, install any operating system, and manage everything from a clean web console. FreeHV runs on the battle-tested Linux + KVM/libvirt stack, so it inherits Linux's enormous hardware support instead of reinventing device drivers — the same approach Proxmox and XCP-ng use. You boot a dedicated box straight into FreeHV; no VMware licensing, no per-socket fees.

![FreeHV dashboard](docs/screenshots/dashboard.png)

## Features

- **Web console** — create, start, stop, force-off, and delete VMs from your browser.
- **In-browser VNC** — boot a guest and click through an OS installer without leaving the browser. The console is proxied through the daemon (no separate VNC client needed).
- **Storage & networking** — auto-created disk and ISO pools, with install media, storage pool, and network all chosen from dropdowns. Live capacity and network status on the dashboard.
- **ISO management** — upload install media from your computer, or paste a URL and have the server download it. No SSH needed. After installing an OS, eject the ISO so the VM boots from its disk.
- **In-place updates** — one-click "Update FreeHV" follows tagged releases from this repo and restarts the service; a separate, clearly-warned action updates the underlying OS packages.
- **Secure by default** — admin login (hashed credential), session cookies with CSRF protection, login throttling, guest VNC bound to loopback (reachable only through the authenticated proxy), and optional TLS.
- **Bare-metal appliance** — provision an existing Linux box with one script, or build an unattended "insert USB, install, done" installer ISO.

## Screenshots

### Dashboard
Host stats, the VM list with per-state controls, and live storage/network panels.

![Dashboard](docs/screenshots/dashboard.png)

### Create a VM
Pick install media, storage pool, and network from dropdowns — no libvirt knowledge required.

![Create VM](docs/screenshots/create-vm.png)

### In-browser console
A full guest console in the browser via noVNC, proxied through the daemon. *(Guest session shown for illustration.)*

![Console](docs/screenshots/console.png)

### Sign in
Single-admin authentication guards the whole interface.

![Login](docs/screenshots/login.png)

## Quick start (try the console now, no KVM required)

You can explore the entire UI on any machine — even Windows/WSL or a Mac — using the built-in mock backend:

```sh
cd freehv-manager
pip install -r requirements.txt
FREEHV_BACKEND=mock FREEHV_AUTH=off python3 app.py
# open https://localhost:5443
```

VMs are simulated, but every screen, dialog, and panel is real.

## Install on real hardware

### Easiest — download the prebuilt installer (no build step)

If a release is available, just grab the ready-to-flash image from the
[**Releases page**](../../releases) — `freehv-installer.iso` — and skip
straight to "Write the ISO to a USB stick" below. The ISO is built
automatically in CI on every release, so it's always current. Verify your
download against the accompanying `freehv-installer.iso.sha256`.

### Option A — provision an existing Debian/Ubuntu box

If you already have a minimal Debian or Ubuntu install on your hypervisor machine:

```sh
cd appliance
sudo ./setup.sh
```

This installs `qemu-kvm` + `libvirt` + the FreeHV daemon, deploys it to `/opt/freehv`, sets up the storage pools and default network, and enables the `freehv-manager` service. When it finishes, open `https://<host>:5443`.

### Option B — build a self-installing USB image

> **Tip:** you usually don't need to do this by hand. This repo ships a GitHub
> Actions workflow (`.github/workflows/build-iso.yml`) that builds the
> installer ISO in the cloud and attaches it to a Release whenever you push a
> `v*` tag. See [`docs/PUBLISHING.md`](docs/PUBLISHING.md). The steps below are
> for building locally.

This produces an installer that turns a blank machine into a FreeHV appliance unattended.

**1. Prerequisites (run the build on Linux — your WSL works fine):**

```sh
sudo apt install xorriso
```

**2. Download a Debian netinst ISO**

Grab `debian-12.x.0-amd64-netinst.iso` (or the current Debian stable netinst) from <https://www.debian.org/distrib/netinst>.

**3. Build the FreeHV installer ISO**

From the repo root:

```sh
cd appliance
./build-appliance.sh /path/to/debian-12.x.0-amd64-netinst.iso freehv-installer.iso
```

The script extracts the Debian ISO, injects the FreeHV preseed and payload, patches both the BIOS (isolinux) and UEFI (GRUB) boot menus to auto-launch the unattended install, and repacks it while preserving the original boot records so it boots on both BIOS and UEFI machines. You'll get `freehv-installer.iso`.

**4. Write the ISO to a USB stick** *(this erases the stick)*

- **Linux / WSL:**
  ```sh
  sudo dd if=freehv-installer.iso of=/dev/sdX bs=4M status=progress oflag=sync
  ```
  (Replace `/dev/sdX` with your USB device — check with `lsblk`. Be certain; the wrong device will be erased.)
- **Windows:** use [Rufus](https://rufus.ie) or [balenaEtcher](https://etcher.balena.io) and select `freehv-installer.iso` in "DD image" mode.

**5. Install onto the target machine**

1. In the target machine's BIOS/UEFI, **enable VT-x (Intel) or AMD-V (AMD)** virtualization, and set USB as the boot device.
2. Boot from the USB. The installer runs **unattended** and **erases the target disk** (it's meant for a dedicated hypervisor box).
3. When it reboots, FreeHV is live at `https://<appliance-ip>:5443`.

**6. First login**

The web admin password is randomly generated on first start and written to the system journal. On the appliance, run:

```sh
journalctl -u freehv-manager | grep 'Initial admin password'
```

Sign in, then change it from the gear (⚙) menu in the console. Also change the OS login — the installer creates user `freehv` with password `changeme`:

```sh
passwd
```

## How it works

```
                Browser (web console + noVNC)
                          │  HTTPS / WebSocket
                          ▼
        FreeHV daemon (Python/Flask)  ──auth, VM lifecycle, VNC proxy
                          │  libvirt API
                          ▼
              libvirt + QEMU/KVM  ──hardware virtualization
                          │
                          ▼
            Linux kernel on bare metal  ──real device drivers
```

Once Linux loads KVM, the kernel runs in VMX/SVM root mode and *is* a type-1 hypervisor by the same definition that makes ESXi one. FreeHV is the thin management layer on top — which is exactly where the missing value was in the open-source world.

## Snapshots

**Snapshots** on any VM. A running VM is saved with its memory (it freezes while that's written) and reverting resumes it at that moment; a powered-off VM saves its disk only. Snapshots live inside the VM's qcow2 file. They are not backups: lose the disk and you lose them too.

## Moving VMs between hosts

1. On one host, **Hosts → Pair host**: enter the other's address and admin password.
2. **Migrate** on a VM. FreeHV checks both hosts first and lists anything in the way.

| VM is | What happens |
|---|---|
| Running | Live migration. Disk and memory are copied while it runs; it pauses only for the switchover. No shared storage needed. VMs with snapshots can't move live. |
| Powered off | Disk and snapshots are copied, and it stays off. |

The original is deleted only after the destination copy is confirmed.

- **Networking.** The `default` network is NAT and private to each host, so a moved VM's open connections drop. For uninterrupted moves, click **+ LAN network** on *every* host and use `lan` for your VMs (wired hosts only; a VM can't talk directly to the host it's on).
- **CPUs.** For hosts with different CPU generations, create VMs with the **Compatible** CPU type. Live moves between Intel and AMD aren't reliable.
- **VMs from v0.1** need a one-time CPU setting update; the Migrate and Snapshots dialogs offer it. Then shut down and start the VM.
- **Security.** Control traffic uses SSH keys limited to libvirt and to the peer's address, but controlling libvirt amounts to controlling the host: pair only machines you run. Live migration data crosses the network **unencrypted**, so use a trusted LAN. Hosts need fixed IPs, with TCP 22, 5443 and 49152–49215 open between them.

## Updating a host without stopping its VMs

FreeHV and libvirt updates don't stop running VMs. A reboot does, so with two paired hosts use **Hosts → Maintenance mode**: it moves every running VM to the other host, updates OS packages, reboots, and brings the VMs back. If a step fails it stops, leaves the VMs where they are, and waits for you. Untick both options to just empty the host for hardware work.

VMs that can't move live (for example, ones with snapshots) can be shut down for the duration instead. Tick **Auto-start** on VMs that should start whenever the host boots.

## One console for every host

Sign in to any paired host to see and manage all of them: hosts, VMs, snapshots, migrations, maintenance and VM screens. If one host is down, open another's address. Pairing works in twos, so with three or more hosts pair each one with each of the others.

What one host asks another to do is signed with the key exchanged at pairing. Passwords, two-factor settings, pairing and FreeHV updates can only be changed on the host itself.

## HTTPS and two-factor login

FreeHV serves HTTPS on port 5443 with its own certificate, so browsers show a warning the first time. Port 5050 redirects there. Use your own certificate with `FREEHV_TLS_CERT` and `FREEHV_TLS_KEY`, or set `FREEHV_TLS=off` behind a proxy.

Turn on two-factor login from the gear menu, on **every** host: any of them can control the others. Locked out? On the host, run `sudo python3 /opt/freehv/freehv-manager/auth.py reset-2fa`.

## AI assistant (optional)

The **Assistant** investigates problems across the cluster and suggests fixes. It works with Claude (your own API key) or a local model behind an OpenAI-style API: Unsloth, llama.cpp, Ollama, LM Studio. Local models need to support tool calls.

- It reads status, logs, VM configuration and, with Claude, VM screens. **Every change waits for your approval.**
- It has no shell and can't delete or revert anything. The full list of fixes is `FIXES` in [`assistant.py`](freehv-manager/assistant.py).
- With Claude, what it reads is sent to Anthropic. Passwords and keys in logs are removed first, on a best-effort basis. Whatever is visible on a VM's screen is sent as is. With a local model nothing leaves your network.

## Repository layout

```
freehv-manager/   the management daemon + web console (Python/Flask)
appliance/        provisioner (setup.sh) + installer-ISO builder
docs/             screenshots and documentation
tests/            two-host lab and end-to-end tests (Linux, root)
```

See [`freehv-manager/README.md`](freehv-manager/README.md) and [`appliance/README.md`](appliance/README.md) for component details.

## Roadmap

**Done:** VM lifecycle · web console · in-browser VNC · storage/network model · authentication & hardening · bare-metal appliance + installer · ISO upload/download · in-app updates (release channel) · snapshots · live and cold migration · maintenance mode · auto-start · cluster console · HTTPS · two-factor login · AI assistant.

**Next candidates:** OVA/qcow2 import · per-VM resource graphs · multi-user roles & audit log · automatic failover · encrypted migration.

## Status & caveats

FreeHV is a young project. The management daemon and UI are exercised with an automated mock backend; the libvirt and ISO-install paths follow standard APIs and have their mechanics verified, but should get a real-hardware shakedown in your environment before you rely on them. Contributions and bug reports welcome.

## License

MIT — see [LICENSE](LICENSE). Vendored noVNC retains its own license under [`freehv-manager/static/novnc/LICENSE.txt`](freehv-manager/static/novnc/LICENSE.txt).
