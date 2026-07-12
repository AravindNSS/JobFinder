# India Job Finder

An interactive Windows command-line tool that searches Naukri, Shine, and Internshala through HireHunt and exports matching roles to CSV.

## Setup

The project uses Python 3.12. From PowerShell in this folder:

```powershell
& "C:\Users\Aravind S\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell blocks activation, run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` for the current terminal, then activate again.

## Run

```powershell
.\.venv\Scripts\Activate.ps1
python .\job_finder.py
```

Enter one or more comma-separated roles, the minimum and maximum years of experience, and a location. Enter `India` for a nationwide search.

Each source is paginated to its supported limit so YOE matches are not lost after an arbitrary result cap. Broad role or nationwide searches can therefore take longer. The terminal reports failed requests and the known Internshala page cap when results may be incomplete.

The tool creates `jobs_YYYYMMDD_HHMMSS.csv` in this directory with these columns:

`role_name`, `company`, `yoe_expected`, `direct_link`, `job_source`, `job_location`

`direct_link` is the job listing or application URL returned by the source. Some listings route through the source job-detail page before the employer application page.

## Tests

```powershell
.\.venv\Scripts\Activate.ps1
python -m unittest -v
```

Job-board adapters can be rate-limited or change independently. A source failure is reported after the run, while results from responsive sources are still exported.
