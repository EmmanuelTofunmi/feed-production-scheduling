# Feed production scheduling prototype

A desktop decision-support prototype for short-term batch scheduling, disruption simulation, capacity search and workforce sensitivity. It uses Python, Tkinter, OR-Tools CP-SAT, SimPy and openpyxl.

## Example data

All bundled production records, resource settings and built-in scenarios are fictional examples. They are not the data used in the dissertation, and their results will not reproduce the dissertation results. Replace the examples with authorised inputs for your own use. Local setup files, result caches and exported workbooks may contain operational data and should not be committed.

## Windows setup

If you have received the packaged Windows app, extract its entire ZIP into a folder and open `FeedSchedulingPrototype.exe`. Keep the accompanying files in the same folder. The instructions below are for running the source code.

Install Python 3.13 with Tkinter and the Python launcher. In PowerShell, from this folder:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tkinter
```

The last command should open a small Tk window. Close it and start the application with:

```powershell
.\.venv\Scripts\python.exe feed_scheduling_dashboard.py
```

Use Setup to review product, resource, capacity and scenario inputs before running a schedule. Capacity and workforce analyses can take time. An unresolved solver result does not establish infeasibility. The prototype is a research decision-support tool and should be used with planner review and validated operating data.

The **User guide** button explains daily overtime, the separate normal Friday cutoff, simulation, capacity search, solver limits and locally saved result caches. It is also available as `USER_GUIDE.txt`. Optional daily overtime is an allowance for each Monday–Friday; a schedule's actual overtime may be smaller and is not necessarily minimal. Capacity analysis searches up or down in steps of five from the entered workload and refines the first interval. When comparing both configurations, the proposed-capacity search can start from the present-capacity result. Its result is a feasible workload found by a local search, not necessarily the maximum, because larger rounded mixes may be untested. A resource-time check provides an automatic stopping point; no manual capacity bound is required.

With workforce early stopping selected, the comparison stops at zero overtime or when two consecutive worker levels produce the same overtime. It also retains a better result already found during the maximum-worker check. Clear the option to compare the full range; a found schedule is not necessarily the one with the least possible overtime.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest test_confidence_intervals test_dashboard_policy test_operating_policy test_weekly_integration test_weekly_overtime_policy test_weekly_schedule_model test_weekly_schedule_validation
```

## Outputs

Use the interface to save setups and export results. Files produced by the application can contain the inputs and results entered by the user. Do not publish those files without reviewing their contents.

## Building a Windows app

After the setup above, install the build tool with `.\.venv\Scripts\python.exe -m pip install pyinstaller`, then run `powershell -ExecutionPolicy Bypass -File .\build_windows.ps1`. The build appears in `dist\FeedSchedulingPrototype`; distribute that entire folder as a ZIP. This build must be created on Windows. Saved setups and result caches for the packaged app are kept under `%LOCALAPPDATA%\FeedSchedulingPrototype`.

The repository version uses fictional examples and is a research prototype, not a validated production system. Confirm results independently and obtain appropriate permission before entering or sharing operational data.
