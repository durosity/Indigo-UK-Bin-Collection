#! /usr/bin/env python
# -*- coding: utf-8 -*-
# UK Bin Collection Plugin
# Author: Durosity
# Based on UKBinCollectionData by robbrad
# https://github.com/robbrad/UKBinCollectionData

import indigo
import json
import socket
import threading
import time
from datetime import datetime

################################################################################
# Configuration
################################################################################
UPDATE_INTERVAL     = 21600     # Default refresh interval: 6 hours (seconds)
LOOP_INTERVAL       = 30        # How often the background loop runs (seconds)
FETCH_TIMEOUT       = 180       # Hard limit for a single council fetch (seconds)
SOCKET_TIMEOUT      = 60        # Default timeout for any network call with no timeout of its own
BACKOFF_BASE        = 900       # First retry after a failure: 15 minutes
STALE_MIN_AGE       = 86400     # Data is stale if older than max(24h, 2x update interval)
DATE_FORMATS        = ["%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"]

# Most council scrapers call requests/urllib without a timeout, so a slow or
# unresponsive council site could block forever. A process-wide default makes
# those calls raise instead of hanging.
socket.setdefaulttimeout(SOCKET_TIMEOUT)


################################################################################
# Helpers
################################################################################
def log(message, level="INFO"):
    indigo.server.log(message, level=level)


def get_ordinal_suffix(day):
    """Get ordinal suffix for a day number (1st, 2nd, 3rd, etc)"""
    if 10 <= day % 100 <= 20:
        return 'th'
    return {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')


def parse_collection_date(date_str):
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(date_str, fmt)
        except (ValueError, TypeError):
            continue
    return None


def format_duration(seconds):
    seconds = int(seconds)
    if seconds < 3600:
        return f"{max(1, seconds // 60)} min"
    hours = seconds / 3600
    return f"{hours:.0f} h" if hours.is_integer() else f"{hours:.1f} h"


_council_meta_cache = None

def council_meta(council_name):
    """Per-council settings from the library's bundled input.json
    (e.g. skip_get_url). Returns {} if unavailable."""
    global _council_meta_cache
    if _council_meta_cache is None:
        _council_meta_cache = {}
        try:
            import os
            import uk_bin_collection
            for base in uk_bin_collection.__path__:
                path = os.path.join(base, "tests", "input.json")
                if os.path.exists(path):
                    with open(path, encoding="utf-8") as f:
                        _council_meta_cache = json.load(f)
                    break
        except Exception:
            pass
    return _council_meta_cache.get(council_name, {})


def has_future_date(bins):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for b in bins:
        d = parse_collection_date(b.get("collectionDate", ""))
        if d is not None and d >= today:
            return True
    return False


################################################################################
class FetchJob:
    """A single council fetch running in its own thread."""

    def __init__(self, args):
        self.args     = args
        self.result   = None
        self.error    = None
        self.started  = time.time()
        self.thread   = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            from uk_bin_collection.uk_bin_collection.collect_data import UKBinCollectionApp
            app = UKBinCollectionApp()
            app.set_args(self.args)
            self.result = app.run()
        except BaseException as e:   # SystemExit from argparse included
            import traceback
            self.error = (f"{type(e).__name__}: {e}", traceback.format_exc())

    @property
    def running(self):
        return self.thread.is_alive()

    @property
    def elapsed(self):
        return time.time() - self.started


################################################################################
class Plugin(indigo.PluginBase):

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        super().__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs)
        self.debug          = pluginPrefs.get("showDebugInfo", False)
        self.deviceList     = {}    # dev.id -> True for active devices
        self.jobs           = {}    # dev.id -> FetchJob currently running
        self.hungJobs       = {}    # dev.id -> FetchJob that exceeded the timeout
        self.nextAttempt    = {}    # dev.id -> epoch time of next allowed fetch
        self.failures       = {}    # dev.id -> consecutive failure count
        self.lastRecompute  = {}    # dev.id -> date of last display recompute


    ########################################
    # Plugin Startup/Shutdown
    ########################################
    def startup(self):
        log(f"UK Bin Collection plugin v{self.pluginVersion} started")
        try:
            from importlib.metadata import version
            log(f"Using uk_bin_collection {version('uk_bin_collection')}")
        except Exception:
            pass
        if self.debug:
            log("Debug logging enabled", "DEBUG")


    def shutdown(self):
        log("UK Bin Collection plugin stopped")


    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if not userCancelled:
            self.debug = valuesDict.get("showDebugInfo", False)
            log(f"Debug logging {'enabled' if self.debug else 'disabled'}")


    ########################################
    # Device Management
    ########################################
    def deviceStartComm(self, dev):
        # Picks up the new states added in 1.2.1 on existing devices
        dev.stateListOrDisplayStateIdChanged()

        if not self.validateDeviceConfig(dev):
            log(f"Device {dev.name} has invalid configuration", "ERROR")
            return

        self.deviceList[dev.id]  = True
        self.nextAttempt[dev.id] = 0     # fetch on the next loop, not here
        self.failures[dev.id]    = int(dev.states.get("consecutiveFailures", 0) or 0)
        log(f"Starting device: {dev.name}")

        # Refresh the display from cached data straight away, so it's correct
        # even before (or if) the first fetch succeeds
        self.recomputeFromCache(dev)


    def deviceStopComm(self, dev):
        log(f"Stopping device: {dev.name}")
        for d in (self.deviceList, self.jobs, self.nextAttempt, self.lastRecompute):
            d.pop(dev.id, None)


    def validateDeviceConfig(self, dev):
        if not dev.pluginProps.get("councilName", "").strip():
            log(f"Device {dev.name} missing council name", "ERROR")
            return False
        if not dev.pluginProps.get("councilUrl", "").strip():
            log(f"Device {dev.name} missing council URL", "ERROR")
            return False
        return True


    ########################################
    # Background loop
    ########################################
    def runConcurrentThread(self):
        try:
            while True:
                now = time.time()
                for dev_id in list(self.deviceList.keys()):
                    try:
                        dev = indigo.devices[dev_id]
                        self.serviceDevice(dev, now)
                    except Exception as e:
                        log(f"Error in background loop for device {dev_id}: {e}", "ERROR")
                self.sleep(LOOP_INTERVAL)
        except self.StopThread:
            pass


    def serviceDevice(self, dev, now):
        # 1. Collect the result of a running fetch, or time it out
        job = self.jobs.get(dev.id)
        if job:
            if not job.running:
                del self.jobs[dev.id]
                if job.error:
                    self.fetchFailed(dev, job.error[0], job.error[1])
                else:
                    self.fetchSucceeded(dev, job.result)
            elif job.elapsed > FETCH_TIMEOUT:
                del self.jobs[dev.id]
                self.hungJobs[dev.id] = job
                self.fetchFailed(dev, f"Timed out after {FETCH_TIMEOUT}s waiting for the council site")

        # 2. Start a new fetch if one is due
        if dev.id not in self.jobs and now >= self.nextAttempt.get(dev.id, 0):
            hung = self.hungJobs.get(dev.id)
            if hung and hung.running:
                # Never stack threads behind one that's still stuck
                if self.debug:
                    log(f"{dev.name}: previous fetch still stuck, skipping this attempt", "DEBUG")
                self.scheduleRetry(dev)
            else:
                self.hungJobs.pop(dev.id, None)
                self.startFetch(dev)

        # 3. Keep the display correct as days pass, regardless of fetches
        if self.lastRecompute.get(dev.id) != datetime.now().date():
            self.recomputeFromCache(dev)

        # 4. Staleness flag
        self.updateStaleFlag(dev)


    ########################################
    # Fetching
    ########################################
    def buildArgs(self, dev):
        p    = dev.pluginProps
        args = [p.get("councilName", "").strip(), p.get("councilUrl", "").strip()]
        for flag, key in (("-p", "postcode"), ("-n", "houseNumber"),
                          ("-u", "uprn"), ("-w", "seleniumUrl")):
            value = p.get(key, "").strip()
            if value:
                args.extend([flag, value])
        # Councils whose module talks to an API directly need -s, otherwise
        # the library fetches the council URL first for no reason
        if council_meta(args[0]).get("skip_get_url"):
            args.append("-s")
        if self.debug:
            log(f"{dev.name}: collector args {args}", "DEBUG")
        return args


    def startFetch(self, dev):
        log(f"Updating bin collection data for {dev.name}")
        dev.updateStateOnServer("lastAttempt", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self.jobs[dev.id] = FetchJob(self.buildArgs(dev))


    def updateFrequency(self, dev):
        try:
            return int(dev.pluginProps.get("updateFrequency", UPDATE_INTERVAL))
        except (TypeError, ValueError):
            return UPDATE_INTERVAL


    def scheduleRetry(self, dev):
        """Exponential backoff: 15 min, 30, 60, 120... capped at the update interval."""
        count = max(1, self.failures.get(dev.id, 1))
        delay = min(BACKOFF_BASE * (2 ** (count - 1)), self.updateFrequency(dev))
        self.nextAttempt[dev.id] = time.time() + delay
        return delay


    def fetchFailed(self, dev, message, tb=None):
        count = self.failures.get(dev.id, 0) + 1
        self.failures[dev.id] = count
        delay = self.scheduleRetry(dev)

        dev.updateStatesOnServer([
            {"key": "lastError",           "value": f"{datetime.now().strftime('%Y-%m-%d %H:%M')} {message}"},
            {"key": "consecutiveFailures", "value": count},
        ])

        # Full detail on the first failure, one line after that
        level = "ERROR" if count == 1 else "WARNING"
        log(f"Error updating {dev.name} (attempt {count}): {message}. "
            f"Retrying in {format_duration(delay)}", level)
        if tb and (self.debug or count == 1):
            log(tb, "DEBUG" if self.debug else "ERROR")


    def fetchSucceeded(self, dev, json_result):
        try:
            if self.debug:
                log(f"Raw JSON result: {json_result}", "DEBUG")
            data = json.loads(json_result)
            bins = data.get("bins", [])
            if not bins:
                raise ValueError("council returned no bin data")
        except Exception as e:
            self.fetchFailed(dev, f"Bad response: {e}")
            return

        if not has_future_date(bins):
            # Keep the cache untouched; this usually means the council moved
            # its lookup and the old page is still serving frozen data
            latest = max((b.get("collectionDate", "") for b in bins), default="?")
            self.fetchFailed(dev, f"Council returned only past collection dates (latest {latest}). "
                                  f"The council site or scraper has probably changed - check the "
                                  f"wiki for current settings")
            return

        previous_failures = self.failures.get(dev.id, 0)
        self.failures[dev.id]    = 0
        self.nextAttempt[dev.id] = time.time() + self.updateFrequency(dev)

        dev.updateStatesOnServer([
            {"key": "allCollections",      "value": json.dumps(bins)},
            {"key": "lastUpdate",          "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            {"key": "lastError",           "value": ""},
            {"key": "consecutiveFailures", "value": 0},
        ])

        self.recomputeFromCache(dev)

        if previous_failures:
            log(f"{dev.name} recovered after {previous_failures} failed attempt(s)")
        else:
            log(f"Successfully updated {dev.name}")


    def updateStaleFlag(self, dev):
        last = dev.states.get("lastUpdate", "")
        stale = True
        if last:
            try:
                age   = (datetime.now() - datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds()
                stale = age > max(STALE_MIN_AGE, 2 * self.updateFrequency(dev))
            except ValueError:
                pass
        if dev.states.get("dataStale") != stale:
            dev.updateStateOnServer("dataStale", stale)
            if stale and last:
                log(f"{dev.name}: bin data is stale (last successful update {last})", "WARNING")


    ########################################
    # Display calculation (from cached data)
    ########################################
    def recomputeFromCache(self, dev):
        """Recalculate next collection and display states from allCollections.

        Runs after every successful fetch and once per day, so 'Today',
        'Tomorrow' and days-until stay correct even when fetches fail.
        """
        self.lastRecompute[dev.id] = datetime.now().date()
        raw = dev.states.get("allCollections", "")
        if not raw:
            return
        try:
            bins = json.loads(raw)
        except ValueError:
            log(f"{dev.name}: cached collection data is unreadable", "WARNING")
            return
        self.processBinData(dev, bins)


    def processBinData(self, dev, bins):
        try:
            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

            future = []
            for bin_item in bins:
                coll_date = parse_collection_date(bin_item.get("collectionDate", ""))
                if coll_date is None:
                    if self.debug:
                        log(f"Could not parse date: {bin_item.get('collectionDate', '')}", "DEBUG")
                    continue
                if coll_date >= today:
                    future.append((coll_date, bin_item.get("type", "Unknown")))

            future.sort(key=lambda x: x[0])

            if not future:
                log(f"No future collections found for {dev.name}", "WARNING")
                dev.updateStatesOnServer([
                    {"key": "nextCollection",     "value": "No upcoming collections"},
                    {"key": "nextCollectionType", "value": ""},
                    {"key": "nextCollectionDays", "value": 0},
                    {"key": "collectionToday",    "value": False},
                    {"key": "collectionTomorrow", "value": False},
                    {"key": "collectionCP",       "value": ""},
                    {"key": "onOffState",         "value": False},
                    {"key": "controlPageLine1",   "value": ""},
                    {"key": "controlPageLine2",   "value": ""},
                    {"key": "controlPageLine3",   "value": ""},
                ])
                return

            next_date     = future[0][0]
            days_until    = (next_date - today).days
            same_day_bins = [t for d, t in future if d == next_date]
            next_type     = " & ".join(same_day_bins)

            collection_key    = f"{next_date.strftime('%Y-%m-%d')}_{'_'.join(same_day_bins)}"
            last_tracked      = dev.states.get("lastTrackedCollection", "")
            manual_status     = dev.states.get("manualBinStatus", "")
            is_new_collection = (collection_key != last_tracked)

            if days_until == 0:
                timing = "today"
            elif days_until == 1:
                timing = "tomorrow"
            else:
                timing = "future"
            auto_status = f"{timing}{self.mapBinType(next_type)}"

            states = [
                {"key": "nextCollection",     "value": next_date.strftime("%Y-%m-%d")},
                {"key": "nextCollectionType", "value": next_type},
                {"key": "nextCollectionDays", "value": days_until},
                {"key": "collectionToday",    "value": days_until == 0},
                {"key": "collectionTomorrow", "value": days_until == 1},
                {"key": "onOffState",         "value": days_until == 0},
            ]

            if is_new_collection:
                # Next collection changed: clear any manual status
                manual_status = ""
                states += [
                    {"key": "manualBinStatus",       "value": ""},
                    {"key": "lastTrackedCollection", "value": collection_key},
                    {"key": "collectionCP",          "value": auto_status},
                ]
                if self.debug:
                    log(f"New collection detected: {collection_key}, using auto status: {auto_status}", "DEBUG")
            elif manual_status:
                states.append({"key": "collectionCP", "value": manual_status})
            else:
                states.append({"key": "collectionCP", "value": auto_status})

            dev.updateStatesOnServer(states)
            self.updateControlPageLines(dev, next_date, next_type, days_until, manual_status)

            if self.debug:
                log(f"Next collection: {next_type} on {next_date.strftime('%Y-%m-%d')} ({days_until} days)", "DEBUG")

        except Exception as e:
            log(f"Error processing bin data for {dev.name}: {e}", "ERROR")
            if self.debug:
                import traceback
                log(traceback.format_exc(), "DEBUG")


    def mapBinType(self, bin_type):
        """Map bin type names to simplified categories for control pages.
        Handles combined types (e.g. 'Recycling & Garden')."""
        def map_single(name):
            n = name.lower()
            if any(w in n for w in ['recycling', 'recycle', 'blue']):
                return 'Recycling'
            if any(w in n for w in ['garden', 'brown', 'green waste', 'compost']):
                return 'Garden'
            return 'Bin'
        return ' & '.join(map_single(t) for t in bin_type.split(' & '))


    def updateControlPageLines(self, dev, next_date, next_type, days_until, manual_status):
        line1 = "Next Collection:"

        if days_until == 0:
            line2 = "Today"
        elif days_until == 1:
            line2 = "Tomorrow"
        else:
            line2 = f"{next_date.day}{get_ordinal_suffix(next_date.day)} {next_date.strftime('%b')}"

        bin_category = self.mapBinType(next_type)
        if manual_status == "putOut":
            line3 = "Bin Put Out"
        elif manual_status == "collected":
            line3 = "Put Bin Away"
        elif days_until == 0:
            line3 = f"Put Out {bin_category}!"
        elif days_until == 1:
            line3 = f"Put Out {bin_category} at 7pm"
        else:
            line3 = bin_category

        dev.updateStatesOnServer([
            {"key": "controlPageLine1", "value": line1},
            {"key": "controlPageLine2", "value": line2},
            {"key": "controlPageLine3", "value": line3},
        ])
        if self.debug:
            log(f"Control Page Lines - L1: {line1}, L2: {line2}, L3: {line3}", "DEBUG")


    ########################################
    # Menu Actions
    ########################################
    def updateAllCollections(self):
        """Queue an immediate fetch for every device (non-blocking)."""
        log("Queued update for all bin collection devices")
        for dev_id in list(self.deviceList.keys()):
            self.nextAttempt[dev_id] = 0


    def viewCouncilWiki(self):
        import webbrowser
        webbrowser.open("https://github.com/robbrad/UKBinCollectionData/wiki")


    ########################################
    # Action Callbacks
    ########################################
    def actionControlSensor(self, action, dev):
        if action.sensorAction == indigo.kSensorAction.RequestStatus:
            log(f"Status requested for {dev.name}")
            self.nextAttempt[dev.id] = 0


    ########################################
    # Custom Actions
    ########################################
    def cycleBinStatus(self, action, dev):
        """Cycle: automatic -> putOut -> collected -> automatic"""
        current = dev.states.get("manualBinStatus", "")
        if current == "":
            log(f"Cycling bin status: automatic -> put out for {dev.name}")
            self.markBinPutOut(action, dev)
        elif current == "putOut":
            log(f"Cycling bin status: put out -> collected for {dev.name}")
            self.markBinCollected(action, dev)
        else:
            log(f"Cycling bin status: {current or 'unknown'} -> automatic for {dev.name}")
            self.resetBinStatus(action, dev)


    def setManualStatus(self, dev, status):
        dev.updateStatesOnServer([
            {"key": "manualBinStatus", "value": status},
            {"key": "collectionCP",    "value": status},
        ])
        self.refreshLinesFromStates(dev, status)


    def refreshLinesFromStates(self, dev, manual_status):
        next_date_str = dev.states.get("nextCollection", "")
        next_type     = dev.states.get("nextCollectionType", "")
        days_until    = dev.states.get("nextCollectionDays", 999)
        if next_date_str and next_type:
            try:
                next_date = datetime.strptime(next_date_str, "%Y-%m-%d")
                self.updateControlPageLines(dev, next_date, next_type, days_until, manual_status)
            except Exception as e:
                if self.debug:
                    log(f"Error updating control page lines: {e}", "DEBUG")


    def markBinPutOut(self, action, dev):
        log(f"Marking bin as put out for {dev.name}")
        self.setManualStatus(dev, "putOut")


    def markBinCollected(self, action, dev):
        log(f"Marking bin as collected for {dev.name}")
        self.setManualStatus(dev, "collected")


    def markBinReturned(self, action, dev):
        log(f"Marking bin as returned for {dev.name}")
        self.resetBinStatus(action, dev)


    def resetBinStatus(self, action, dev):
        log(f"Resetting bin status to automatic for {dev.name}")
        dev.updateStateOnServer("manualBinStatus", "")
        # Recompute from cache gives the correct automatic status and lines
        self.recomputeFromCache(dev)
