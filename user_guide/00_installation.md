# Installation Tutorial

There are two ways to install Agentic-J. Pick one; do not mix them.

| | **A. Ready-made image** (recommended) | **B. From GitHub** |
|---|---|---|
| What you get | The latest release, from [Docker Hub](https://hub.docker.com/r/mmvlab/agentic_j/tags) | The newest code, including changes since the last release |
| What you need | Docker | Docker, Git and Git LFS |
| First start | Download of about 6 GB | You build the image yourself: an hour or more |
| Steps | [With the terminal](#install-with-the-terminal) or [with Docker Desktop only](#install-with-docker-desktop-only-no-terminal) | [Install from GitHub](#install-from-github-newest-version) |

The image contains everything: Fiji with its plugins, napari, the Python tools and the knowledge base. Route A needs neither Git nor a copy of the code.

There is also a video of the installation on macOS and Linux:

[![Installing Agentic-J on macOS and Linux](https://img.youtube.com/vi/Mu01GtcNffs/hqdefault.jpg)](https://www.youtube.com/watch?v=Mu01GtcNffs)

---

## What you need

- At least 12 GB of RAM (16 GB is more comfortable for large images) and about 30 GB of free disk space.
- An API key from **OpenAI** or **OpenRouter**. See [Which key to use](01_getting_started.md#2-which-key-to-use).

---

## Install with the terminal

### 1. Install Docker

**macOS and Windows:** install [Docker Desktop](https://www.docker.com/products/docker-desktop/) and start it. Open **Settings > Resources** and give Docker at least **12 GB** of memory. On Windows, Docker Desktop usually runs on WSL 2, and the memory limit is then set in WSL's own settings instead ([Docker's resource settings](https://docs.docker.com/desktop/settings-and-maintenance/settings/#resources)).

**Linux:** install [Docker Engine](https://docs.docker.com/engine/install/), then let your user run Docker without `sudo`:

```bash
sudo usermod -aG docker $USER
```

Log out and back in.

Check that Docker works:

```bash
docker run --rm hello-world
```

### 2. Download the image

```bash
docker pull mmvlab/agentic_j:0.4.0-cpu
```

The download is about 6 GB and happens once. `0.4.0-cpu` works on Intel/AMD computers and on Apple Silicon Macs (M1 and later); Docker picks the right one by itself. With an NVIDIA graphics card, see [NVIDIA graphics card](#nvidia-graphics-card-optional-ready-made-image) instead.

### 3. Make a folder for your images

Go to the place where Agentic-J should keep its files, for example your Documents folder, and create a `data` folder:

```bash
mkdir data
```

**On Linux,** also let Agentic-J write into it:

```bash
chmod a+rwx data
```

Agentic-J runs as user id 1000 inside the container and can only write to a folder of yours if that is your own user id. `id -u` shows yours; if it prints `1000`, you can skip this. macOS and Windows do not need it.

Put your images into `data`. Agentic-J writes its results and chats there too. Inside Agentic-J, the folder is called `/app/data`. Create the folder yourself before step 4: on Linux, a folder that Docker creates belongs to the administrator, and Agentic-J cannot write into it. Use a new, empty folder: a `data` folder from another Agentic-J installation holds files Agentic-J may not be allowed to change.

### 4. Start Agentic-J

Run this in the folder that contains `data`. Replace the key with yours, and choose a password for the screen:

```bash
docker run -d --name agentic-j \
  -p 6080:6080 \
  -v "$PWD/data":/app/data \
  -e OPENAI_API_KEY=sk-... \
  -e VNC_PASSWORD=choose-a-password \
  mmvlab/agentic_j:0.4.0-cpu
```

- With an OpenRouter key, write `-e OPEN_ROUTER_API_KEY=sk-or-...` instead of the `OPENAI_API_KEY` line.
- On Windows PowerShell, put the whole command on one line and leave out the `\` characters.
- `VNC_PASSWORD` protects the screen. Without it, anyone who can reach port 6080 on your computer could see and use Agentic-J.

### 5. Open it

Wait about a minute, then open this address in your browser:

```
http://localhost:6080/vnc.html
```

Click **Connect** and enter your `VNC_PASSWORD`. Fiji and the Agentic-J chat window appear.

To stop and start it again later:

```bash
docker stop agentic-j
docker start agentic-j
```

---

## Install with Docker Desktop only (no terminal)

This route uses only the Docker Desktop window, on macOS, Windows or Linux.

1. **Install Docker Desktop** from [docker.com](https://www.docker.com/products/docker-desktop/) and start it. Open **Settings > Resources** and set **Memory** to at least **12 GB**. On Windows with WSL 2, the memory limit is set in WSL's own settings instead ([Docker's resource settings](https://docs.docker.com/desktop/settings-and-maintenance/settings/#resources)).
2. **Download the image.** Type `mmvlab/agentic_j` into the search bar at the top of Docker Desktop. Choose the tag **`0.4.0-cpu`** and click **Pull**. The download is about 6 GB.
   If the search does not find it, open Docker Desktop's **Terminal** (bottom right) and run `docker pull mmvlab/agentic_j:0.4.0-cpu`.
3. **Create a folder** for your images and results, for example `Agentic-J-data` in your Documents folder.
4. **Start it.** Go to **Images**, click **▶ Run** next to `mmvlab/agentic_j`, and open **Optional settings**:

   | Field | Enter |
   |-------|-------|
   | Container name | `agentic-j` |
   | Host port | `6080` |
   | Volumes: Host path | the folder from step 3 |
   | Volumes: Container path | `/app/data` |
   | Environment variable | `OPENAI_API_KEY` = your key (or `OPEN_ROUTER_API_KEY` = your OpenRouter key) |
   | Environment variable | `VNC_PASSWORD` = a password you choose |

   Click **Run**. `VNC_PASSWORD` matters: Docker Desktop makes the port reachable from other computers on your network, and without a password anyone there could see and use your screen.
5. **Open it.** Go to **Containers** and click the link **6080:6080** next to `agentic-j`. In the page that opens, click **Connect** and enter your `VNC_PASSWORD`. Fiji and the chat window appear.
6. **Next time**, start and stop the `agentic-j` container with the ▶ and ■ buttons in **Containers**. Your settings are kept. Put your images into the folder from step 3; results and chats are saved there too and survive deleting the container.

The Run dialog has no GPU option, so this route always runs on the CPU.

---

## NVIDIA graphics card (optional, ready-made image)

With an NVIDIA GPU, Cellpose, StarDist, micro-sam and fine-tuning run much faster: seconds per image instead of minutes. Macs have no NVIDIA GPU and use the CPU image.

1. Install the NVIDIA driver and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html). On Windows, Docker Desktop with WSL 2 supports NVIDIA GPUs without the toolkit.
2. Pick the image that fits your driver (`nvidia-smi` shows the driver version):

   | Driver | Image |
   |--------|-------|
   | 570 or newer | `mmvlab/agentic_j:0.4.0-cu128` |
   | 560 or newer | `mmvlab/agentic_j:0.4.0-cu126` |

3. Download it and start it as in steps 2 and 4 above, with `--gpus all` added:

   ```bash
   docker pull mmvlab/agentic_j:0.4.0-cu128
   docker run -d --name agentic-j --gpus all \
     -p 6080:6080 \
     -v "$PWD/data":/app/data \
     -e OPENAI_API_KEY=sk-... \
     -e VNC_PASSWORD=choose-a-password \
     mmvlab/agentic_j:0.4.0-cu128
   ```

The GPU images are for Intel/AMD (amd64) computers only.

---

## Image tags on Docker Hub

| Tag | For |
|-----|-----|
| `0.4.0-cpu` | Every computer, CPU only (Intel/AMD and Apple Silicon) |
| `0.4.0-cu126` | NVIDIA GPU, driver 560+ |
| `0.4.0-cu128` | NVIDIA GPU, driver 570+ |

The older `latest`, `cpu`, `gpu` and `slim-*` tags belong to earlier versions.

---

## Changing the key (ready-made image)

The key is fixed when the container is created. Remove the container and start it again with the new key, as in step 4. Your `data` folder is kept:

```bash
docker rm -f agentic-j
```

In Docker Desktop: delete the container in **Containers**, then do step 4 again.

---

## Updating to a new version (ready-made image)

Download the new version, remove the old container and start it again with the new tag. Replace `<version>` with the new version number:

```bash
docker pull mmvlab/agentic_j:<version>-cpu
docker rm -f agentic-j
```

Then run the command from step 4 with `<version>-cpu` at the end. Your images, results and chats stay in your `data` folder. If Fiji shows a "Macro Error" after the update, see the release notes of the new version.

---

## Install from GitHub (newest version)

This route builds the image on your computer from the newest code. It does not use the image from Docker Hub.

1. **Install Docker** as in [step 1](#1-install-docker) above.
2. **Install Git and Git LFS.** The knowledge base is stored with Git LFS; without it you get empty placeholder files and the agent cannot find plugins or documentation.
   - macOS (with [Homebrew](https://brew.sh/)): `brew install git git-lfs`
   - Linux (Ubuntu/Debian): `sudo apt install git git-lfs`
   - Windows: install [Git for Windows](https://git-scm.com/downloads), which includes Git LFS.

   Then, once:

   ```bash
   git lfs install
   ```

3. **Download the code:**

   ```bash
   git clone https://github.com/MMV-Lab/Agentic-J.git
   cd Agentic-J
   ```

   Check that the knowledge base was downloaded: this file should be over 100 MB, not about 130 bytes.

   ```bash
   ls -lh qdrant_data/collection/BioimageAnalysisDocs/storage.sqlite
   ```

   If it is tiny, run `git lfs install` and then `git lfs pull` in the `Agentic-J` folder.

4. **Add your key.** Copy the template and fill in one key:

   ```bash
   cp .env.template .env
   nano .env
   ```

   In `nano`, save with `Ctrl+O`, `Enter` and exit with `Ctrl+X`. Do not add an `IMAGENTJ_IMAGE` line: that would switch to the Docker Hub image, whose code can be older than the code you just downloaded.

5. **On Linux, let Agentic-J write into `data/`** (skip this if `id -u` prints `1000`; see [step 3](#3-make-a-folder-for-your-images) for why). The folder already holds files Agentic-J updates, so this goes through all of it:

   ```bash
   chmod -R a+rwX data
   ```

6. **Build and start:**

   ```bash
   docker compose up --build
   ```

   The first build takes an hour or more. When the terminal stops scrolling, open `http://localhost:6080/vnc.html` and click **Connect**. Put your images in the `data/` folder inside `Agentic-J/`. To stop, press `Ctrl+C` or run `docker compose down`.

**With an NVIDIA GPU (Linux):** set up the driver, nvidia-container-toolkit and CDI as described in the [GPU guide](../README.md#gpu-support-optional), then build and start with the GPU file:

```bash
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up --build
```

**Updating:** in the `Agentic-J` folder, get the newest code and rebuild:

```bash
git pull
docker compose up --build
```

---

## If something goes wrong

| Problem | What to do |
|---------|------------|
| `permission denied ... docker.sock` (Linux) | Run the `usermod` command from step 1, then log out and back in. |
| `port is already allocated` | Another program uses port 6080. Stop it, or use `-p 6081:6080` and open `localhost:6081/vnc.html`. |
| `The container name "/agentic-j" is already in use` | It already exists. Start it with `docker start agentic-j`, or remove it with `docker rm -f agentic-j` and run step 4 again. |
| The container stops with exit code 137 | Docker ran out of memory. Give Docker more memory in **Settings > Resources**. |
| The container stops right away, and `docker logs agentic-j` says the folder belongs to root (Linux) | Docker created the `data` folder because it did not exist yet. Run `docker rm -f agentic-j`, then `sudo chown $USER data` and `chmod a+rwx data`, and start again with step 4. |
| The page says "Failed to connect to server", and `docker logs agentic-j` ends with `PermissionError: [Errno 13] Permission denied: '/app/data/...'` (Linux) | Agentic-J (user id 1000) cannot write to your `data` folder. Run `chmod a+rwx data`, then `docker start agentic-j`. If the error names a file inside the folder, the folder was used before, for example by another Agentic-J installation: use a new, empty folder instead (step 3). |
| The page at `localhost:6080` does not load | Wait another minute; the first start takes longer. `docker logs agentic-j` shows what it is doing. |

For anything else, use the **Report Issue** button in the chat window or email **agentj.help@gmail.com**.

---

Developers who want to change the code or build the image themselves: see the [README](../README.md).
