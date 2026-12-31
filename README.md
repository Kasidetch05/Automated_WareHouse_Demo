<div align="center">

<img src="docs/simulation.gif" alt="3D simulation: the crane takes a pallet out of the rack while forklifts, picking robots and mobile robots work around it" width="100%">

# Automated Warehouse (AS/RS)

**An automated storage and retrieval system, simulated on one PC.**<br>
PLC logic in OpenPLC, operator panel in CODESYS, and a 3D machine, SQL history and live dashboard in Python.

![IEC 61131-3 Structured Text](https://img.shields.io/badge/IEC_61131--3-Structured_Text-566274?style=flat-square)
![OpenPLC Runtime v4](https://img.shields.io/badge/OpenPLC-Runtime_v4-2C4C78?style=flat-square)
![CODESYS 3.5 SP22](https://img.shields.io/badge/CODESYS-3.5_SP22-E9602F?style=flat-square)
![Modbus TCP](https://img.shields.io/badge/Modbus-TCP-0F7B57?style=flat-square)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?style=flat-square&logo=python&logoColor=white)
![SQLite 3](https://img.shields.io/badge/SQLite-3-003B57?style=flat-square&logo=sqlite&logoColor=white)

[How it works](#how-it-works) &nbsp;|&nbsp; [Live dashboard](#live-dashboard) &nbsp;|&nbsp; [Operator panel](#operator-panel) &nbsp;|&nbsp; [Fault handling](#fault-handling) &nbsp;|&nbsp; [Getting started](#getting-started) &nbsp;|&nbsp; [Signal map](#signal-map) &nbsp;|&nbsp; [SQL history](#sql-history)

</div>

## Overview

One crane serves a rack with 24 bins (6 columns, 4 levels). Pallets arrive on the infeed conveyor, the crane stores them in free bins, and it ships other pallets through the outfeed conveyor.

The simulation is only the machine. It has motors and sensors, but no control logic. OpenPLC makes every decision, and the warehouse runs only while the simulation and the CODESYS panel are both connected to it.

| Part | Built with | What it does |
| :--- | :--- | :--- |
| **Control logic** | OpenPLC, Structured Text | Runs the conveyors, the crane sequence, the operating modes and eight alarms in a 20 ms cycle |
| **Operator panel** | CODESYS | START, STOP and RESET, with the current mode, crane step and alarm |
| **3D machine** | Python, Panda3D | Crane with three axes, conveyors and sensors, surrounded by forklifts, trucks and robots |
| **SQL history** | Python, SQLite | Records every pallet, crane job and alarm |
| **Dashboard** | Python, HTML, CSS, JavaScript | Shows the rack, the crane and the faults live in the browser |

## How it works

All parts talk to OpenPLC over Modbus TCP.

```mermaid
flowchart LR
    HMI["Operator panel<br/>CODESYS"]
    PLC["Control logic<br/>OpenPLC"]
    SIM["3D machine<br/>simulation.py"]
    WEB["Dashboard<br/>dashboard.py"]
    DB[("SQL history<br/>warehouse.db")]

    HMI <-- "buttons, status" --> PLC
    PLC <-- "motors, sensors" --> SIM
    PLC -- "live signals" --> WEB
    WEB <--> DB

    classDef main fill:#2C4C78,stroke:#2C4C78,color:#FFFFFF
    classDef part fill:#E4ECF6,stroke:#2C4C78,color:#1B2434
    class PLC main
    class HMI,SIM,WEB,DB part
```

- The **panel** sends START, STOP and RESET and shows the mode, the crane step and the alarm.
- The **3D machine** receives motor commands and target positions, and reports its sensors and the crane position.
- The **dashboard** only reads. It never sends a command.

The panel and the 3D machine also send a heartbeat. If one of them is silent for 2 seconds, the warehouse stops.

### One crane job

Every job has eight steps. In each step, OpenPLC sends a target position, waits until the crane has arrived, and moves on to the next one. Store jobs and ship jobs alternate.

```mermaid
flowchart TB
    subgraph take["Take the pallet"]
        direction LR
        S10["10<br/>Drive to pallet"] --> S20["20<br/>Fork out"] --> S30["30<br/>Lift"] --> S40["40<br/>Fork in"]
    end
    subgraph bring["Bring it to its place"]
        direction LR
        S50["50<br/>Carry pallet"] --> S60["60<br/>Fork out"] --> S70["70<br/>Put down"] --> S80["80<br/>Fork in"]
    end
    take --> bring

    classDef step fill:#E4ECF6,stroke:#2C4C78,color:#1B2434
    class S10,S20,S30,S40,S50,S60,S70,S80 step
    style take fill:none,stroke:#8FA3BF
    style bring fill:none,stroke:#8FA3BF
```

## Live dashboard

<img src="docs/dashboard.png" alt="Live dashboard with the 24 bins, the crane position, the connections and the latest activity" width="100%">

- **Rack:** all 24 bins with pallet number and product. Click a bin to see its history.
- **Crane:** current step, position, height and fork.
- **Faults:** one lamp each for infeed jam, drive fault, pallet lost and outfeed jam.
- **More pages:** all pallets, crane jobs with charts, and the alarm history.

The dashboard reads OpenPLC ten times a second and sends every change to the browser. It uses only the web server from the Python standard library, so there is no web framework to install.

## Operator panel

<div align="center">
<img src="docs/panel.png" alt="CODESYS operator panel with START, STOP, RESET, mode, crane step and alarm" width="520">
</div>

- **START** begins automatic mode. The simulation and the panel must be connected, the E-stop released and the crane homed.
- **STOP** switches off all motors. START continues the job.
- **RESET** clears an alarm. After that, the warehouse waits for START.
- **Status:** the current mode, the crane step and the active alarm.

The panel runs in CODESYS and in the browser at `http://localhost:8080/webvisu.htm`.

## Fault handling

<img src="docs/fault.png" alt="Dashboard during an infeed jam: a red line tells the operator what to do, and the infeed lamp is red" width="100%">

An alarm switches off all motors and stays on until RESET. The warehouse starts again only after START. Five of the alarms can be tried with one key in the simulation window.

| Alarm | Meaning | Detected | Key |
| :--- | :--- | :--- | :---: |
| E-stop | The emergency stop is pressed | At once | `E` |
| Simulation lost | The heartbeat of the machine is missing | After 2 s | |
| Infeed jam | A pallet is stuck at the start of the infeed | After 10 s | `J` |
| Outfeed jam | A pallet is stuck at the start of the outfeed | After 10 s | `K` |
| Crane too slow | One crane step does not finish | After 20 s | |
| Drive fault | A crane motor reports a fault | At once | `F` |
| Bin already full | There is already a pallet in the target bin | On arrival | |
| Pallet lost | The pallet is no longer on the fork | At once | `L` |

*Simulation lost* clears itself when the signal is back. All other alarms need RESET.

**Test results,** measured by a script on a second copy of the system:

- E-stop in each of the eight crane steps: all motors off within 0.15 s
- 114 random faults and button presses: no collision, no movement while stopped, and it always started again
- After every fault test, the stock in the SQL file matched the machine

## Getting started

Tested on Windows 11 with Python 3.13, OpenPLC Editor 4.3, CODESYS 3.5 SP22 Patch 2 (64-bit) and Docker Desktop.

### 1. Start the PLC runtime

```bash
docker run -d --name openplc-runtime -p 8443:8443 -p 1502:1502 --cap-add SYS_NICE --cap-add SYS_RESOURCE -v openplc-runtime-data:/var/run/runtime ghcr.io/autonomy-logic/openplc-runtime:latest
```

### 2. Load the PLC program

Open this folder as a project in OpenPLC Editor. Connect to the runtime at `127.0.0.1`, create a user the first time, and upload the program. From then on, the program starts by itself with the container.

### 3. Start the operator panel

Open `WarehouseHMI.project` in CODESYS and start the PLC with the CODESYS Control icon in the Windows tray. The first time, double-click **Device** and choose your computer with **Scan Network**. Then choose **Online > Login** and **Debug > Start**.

### 4. Start the machine and the dashboard

```bash
pip install pymodbus==3.17.0 panda3d==1.10.16 panda3d-simplepbr==0.13.1
```

Use one terminal for each program:

```bash
python simulation.py
```

```bash
python dashboard.py
```

### 5. Check the connections and press START

```bash
python test_connection.py
```

```text
ON   OpenPLC Runtime
ON   OpenPLC program
ON   Simulation
ON   CODESYS
```

The crane first drives to its start position by itself. When it has arrived and all four parts are ON, press **START** on the operator panel.

### Simulation controls

| Input | Action |
| :--- | :--- |
| Left mouse button | Turn the camera |
| Right mouse button | Move the camera |
| Mouse wheel | Zoom |
| `Home` | Reset the camera |
| `E` `J` `K` | E-stop, infeed jam, outfeed jam (press again to clear) |
| `F` `L` | Drive fault, lose the pallet on the crane |
| `R` | Start over |
| `Esc` | Close the window |

## Signal map

All signals are 16-bit words. The Modbus holding register is 1024 + the word number, so `MW60` is register 1084.

<details>
<summary><b>Show all signals</b></summary>

<br>

**Simulation to OpenPLC**

| Word | Signal |
| :--- | :--- |
| `MW0` | Heartbeat |
| `MW1` | Sensors, bits 0 to 7: E-stop healthy, infeed entry, infeed end, outfeed start, outfeed exit, pallet on the fork, pallet in front of the fork, barcode valid |
| `MW2` | Barcode (pallet number) |
| `MW3` to `MW5` | Crane position X, Y and Z in mm |
| `MW6` | Bits 0 to 3: drive fault X, Y and Z, crane homed |
| `MW7`, `MW8` | Full bins 1 to 24, one bit for each bin |
| `MW200` to `MW225` | Pallet numbers on the crane, in bins 1 to 24 and at the end of the infeed |

**OpenPLC to simulation**

| Word | Signal |
| :--- | :--- |
| `MW20` | Bits 0 to 6: infeed motor, outfeed motor, crane X, Y and Z on, drive to start position, reset the drives |
| `MW21` to `MW23` | Crane target X, Y and Z in mm |

**CODESYS to OpenPLC**

| Word | Signal |
| :--- | :--- |
| `MW40` | Buttons: bit 0 START, bit 1 STOP, bit 3 RESET |
| `MW42` | Heartbeat |

**OpenPLC status**

| Word | Signal |
| :--- | :--- |
| `MW60` | Heartbeat |
| `MW61` | Mode: 0 stopped, 2 auto, 3 alarm |
| `MW62` | Crane step: 0 waiting, 10 to 80 working |
| `MW65` | Alarms, bits 0 to 7 in the order of the alarm table above |

</details>

## SQL history

`dashboard.py` writes every pallet, crane job and alarm into the SQLite file `warehouse.db`. To record without the web page, run `database.py` instead.

| Name | Content |
| :--- | :--- |
| `products` | What is on the pallets |
| `bins` | The 24 places in the rack |
| `pallets` | Every pallet that came in, and where it is now |
| `moves` | Every finished crane job |
| `alarms` | When an alarm came and when it went away |
| `stock` (view) | What is in each bin right now |
| `history` (view) | Crane jobs with pallet number and product |

You can ask the database from the terminal:

```bash
python database.py "SELECT job, COUNT(*) AS jobs, ROUND(AVG(seconds), 1) AS sec FROM moves GROUP BY job"
```

```text
job    jobs  sec
-----  ----  ----
move   3     4.2
ship   81    10.0
store  82    12.5
```

A `move` job brings a pallet from one bin to another. This happens when an alarm interrupts a ship job: after RESET and START, the crane puts the pallet into the next free bin.

## Project structure

```text
Automated-Warehouse-Project/
├── pous/programs/main.st    PLC program in Structured Text
├── devices/                 OpenPLC device and Modbus settings
├── project.json             OpenPLC Editor project
├── WarehouseHMI.project     CODESYS project with the operator panel
├── simulation.py            3D machine
├── dashboard.py             Live dashboard, also records the SQL history
├── database.py              SQL recorder and query tool
├── test_connection.py       Shows which parts are connected
├── web/                     Dashboard page
└── docs/                    Pictures for this README
```

## Good to know

> [!NOTE]
> Without a license, CODESYS Control runs in demo mode and stops after a limited time. The warehouse then stands still. Start the PLC again and press START.

> [!WARNING]
> This is a simulation for learning and demonstration. The E-stop is a normal PLC signal, not a safety function. Do not use this program to control a real machine.
