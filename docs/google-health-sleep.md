# Sleep data from Google Health (Fitbit): feasibility notes

Status: **investigation only**, nothing built yet. Written December 2026;
Google's health APIs changed a lot in 2026, so recheck the details before
building.

## Goal

Import sleep sessions from a Fitbit or Pixel Watch and line them up with the
oximeter recordings:

* **Sleep-stage band on the chart** (awake / light / deep / REM) under the
  SpO₂ and pulse panels, to show which stage each dip happened in.
  Desaturations are often worse in REM sleep.
* **Dips per hour of sleep** as well as per hour of recording. Time awake in
  bed dilutes the current index.
* **Sleep totals for the report:** total sleep time, time awake after sleep
  onset, and time to fall asleep.

The first target device is the **Fitbit Sense 2**, which records sleep stages.

## Routes to the data

| Route | What it is | Verdict |
|---|---|---|
| **Google Health API** | REST API (v4 beta) on ordinary Google OAuth 2.0. It replaced the Fitbit Web API, whose endpoints stopped working on 2 November 2026. Sleep is a supported data type, with sessions, stages, and a nap or main-sleep flag. | **Chosen for automatic sync.** Needs a Google Cloud project and an OAuth client. Health scopes are restricted: apps need Google's OAuth verification before production. A personal app in testing mode, with the owner as the only test user, should be enough for this project, but that's unconfirmed for health scopes. |
| **Google Takeout** | Download an archive (takeout.google.com, select Fitbit). Sleep is in `sleep-*.json` files. | **Fallback, and the quickest experiment.** No credentials. Manual, exports all data rather than a date range, and the JSON format is undocumented, so inspect a real export first. |
| **Health Connect** | Android on-device health store. | **Not practical:** on-device only, so it would need an Android app. |
| **Google Fit APIs** | The older Fit REST/Android APIs. | **Don't use:** supported only until the end of 2026. |

## API notes (to confirm when building)

* Sleep scopes: `.../sleep.readonly` (read) and `.../sleep.writeonly`; we only
  need read access.
* Operations on sleep data points: list, get, reconcile, create, update, and
  batchDelete. Reference: `users.dataTypes.dataPoints` (v4beta).
* Stages: LIGHT, DEEP, REM, AWAKE. Sleep Score is reportedly not exposed.
* The API also has oxygen-saturation data. Google notes it drops invalid
  measurements, so it's sparser than the device shows. A watch's SpO₂ is
  not a substitute for the oximeter, but could be a cross-check.
* Old Fitbit OAuth tokens don't carry over.

## Design notes for the integration

* **Clock alignment:** the watch and the oximeter keep separate clocks. A few
  minutes of drift would put stages next to the wrong dips. Store sleep
  stages with their own timestamps (UTC from the API, converted to local),
  sync the oximeter clock before recording, and consider an adjustable
  offset per session.
* **Accuracy:** consumer sleep stages are estimated from movement and heart
  rate, not measured as in a sleep lab. Label them as estimates in the UI and
  the report.
* **Storage:** a separate table in the same local library (sleep sessions plus
  stage intervals), linked to oximetry sessions by time overlap. The schema
  change needs a migration (see CLAUDE.md).
* **Credentials:** OAuth client secrets and refresh tokens stay out of the
  repo, for example in the user's profile folder or the Windows Credential
  Manager. Never commit them.
* **Privacy:** sleep data is personal health data. It lives only in the local
  library; the repo holds the import code and synthetic test data (see
  "Privacy" in CLAUDE.md).
* **Dependencies:** OAuth and REST can be done with the standard library
  (`urllib`, a localhost redirect for the sign-in), keeping pyserial as the
  only dependency. Ask before adding a Google client library.

## Next steps

1. Create a Google Cloud project, enable the Google Health API, and configure
   an OAuth consent screen in testing mode with the owner as test user.
   Confirm that the sleep scopes work without verification for that use.
2. Fetch a few nights of sleep sessions and inspect the stage data, locally
   and outside the repo.
3. Decide the storage schema and the chart band, then build the import with
   a fake API response in the tests.

## Sources

* [Google Health API: sleep](https://developers.google.com/health/data-types/sleep)
* [Google Health API: migration from the Fitbit Web API](https://developers.google.com/health/migration/api-specifications)
* [Google Health API reference: users.dataTypes.dataPoints](https://developers.google.com/health/reference/rest/v4beta/users.dataTypes.dataPoints)
* [Android: Google Fit migration guide](https://developer.android.com/health-and-fitness/health-connect/migration/fit)
* [Validic: Fitbit to Google Health API transition guide](https://help.validic.com/space/VCS/5513478151/Fitbit+to+Google+Health+API+Developer+Transition+Guide)
* [Fitbit Community: sleep stages in the data export](https://community.fitbit.com/t5/Fitbit-Premium/Export-sleep-data-on-google-account-not-showing-sleepstages/td-p/5407413)
