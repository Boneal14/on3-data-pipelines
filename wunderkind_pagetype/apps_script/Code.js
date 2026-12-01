/**
 * Wunderkind "pagetype report" email -> BigQuery (ga4-on3-media.wunderkind.daily_pagetype_revenue).
 *
 * Runs as brandon.oneal@on3.com. Needs the BigQuery advanced service (appsscript.json).
 * Entry points (run from the Apps Script editor):
 *   runScheduled()               what the triggers call: load the newest report from the last 3 days
 *   installTriggers()            (re)create the 10:30 and 14:00 America/Chicago triggers, removing duplicates
 *   checkLatest()                read-only: find the newest email and validate the CSV, load nothing
 *   backfillMessage('<msg id>')  load one specific email by Gmail message ID
 *   backfillDate('2026-11-20')   load the report whose file is pagetype_report_20261120.csv
 *   backfillFrom('2026-11-20')   load every report from that report date through the newest, oldest first
 *
 * See ../README.md.
 */

var CONFIG = {
  projectId: 'ga4-on3-media',
  datasetId: 'wunderkind',
  stageTable: '_stage_pagetype',
  targetTable: 'daily_pagetype_revenue',
  location: 'US',
  sender: 'no-reply@wunderkind.co',
  subject: 'pagetype report',
  fileRegex: /^pagetype_report_(\d{4})(\d{2})(\d{2})\.csv$/i,
  expectedHeader: 'date,pagetype,impressions,approx_revenue',
  lookbackDays: 3,
  alertEmail: 'brandon.oneal@on3.com',
  timeZone: 'America/Chicago',
  triggerHandler: 'runScheduled',
  triggerTimes: [{ hour: 10, minute: 30 }, { hour: 14, minute: 0 }],
  // After this hour (Chicago), the scheduled run warns if today's email has not arrived.
  staleWarnAfterHour: 13
};

var STAGE_SCHEMA = [
  { name: 'date', type: 'DATE', mode: 'NULLABLE' },
  { name: 'pagetype', type: 'STRING', mode: 'NULLABLE' },
  { name: 'impressions', type: 'INTEGER', mode: 'NULLABLE' },
  { name: 'approx_revenue', type: 'FLOAT', mode: 'NULLABLE' }
];

// ---------------------------------------------------------------- entry points

/** Trigger handler. Loads the newest report from the last CONFIG.lookbackDays days. */
function runScheduled() {
  withAlerts_('runScheduled', function () {
    var found = findLatestReport_();
    if (!found) {
      throw new Error('No "' + CONFIG.subject + '" email with a ' + 'pagetype_report_YYYYMMDD.csv attachment from ' +
        CONFIG.sender + ' in the last ' + CONFIG.lookbackDays + ' days.');
    }
    var result = loadReport_(found, { force: false });
    warnIfStale_(found);
    return result;
  });
}

/** Read-only check: finds the newest email and validates its CSV header and row count. Loads nothing. */
function checkLatest() {
  var found = findLatestReport_();
  if (!found) {
    Logger.log('No matching email in the last %s days.', CONFIG.lookbackDays);
    return null;
  }
  var csv = readCsv_(found.attachment);
  var info = {
    messageId: found.message.getId(),
    received: found.message.getDate(),
    file: found.fileName,
    reportDate: found.reportDate,
    dataRows: csv.dataRows
  };
  Logger.log(JSON.stringify(info));
  return info;
}

/**
 * Loads one specific email by Gmail message ID (from the message URL or "Show original").
 * Pass force=true to load a file older than what is already loaded for its dates (see README "Backfill").
 */
function backfillMessage(messageId, force) {
  return withAlerts_('backfillMessage(' + messageId + ')', function () {
    var message = GmailApp.getMessageById(messageId);
    if (!message) throw new Error('No Gmail message with id ' + messageId);
    var found = reportFromMessage_(message);
    if (!found) throw new Error('Message ' + messageId + ' has no pagetype_report_YYYYMMDD.csv attachment.');
    return loadReport_(found, { force: !!force });
  });
}

/** Loads the report for one report date ('YYYY-MM-DD' = the date in the file name). */
function backfillDate(reportDate, force) {
  return withAlerts_('backfillDate(' + reportDate + ')', function () {
    var reports = findReportsSince_(shiftDate_(reportDate, -1)).filter(function (r) {
      return r.reportDate === reportDate;
    });
    if (!reports.length) throw new Error('No email found with pagetype_report_' + reportDate.replace(/-/g, '') + '.csv');
    return loadReport_(reports[reports.length - 1], { force: !!force });
  });
}

/**
 * Loads every report from reportDate ('YYYY-MM-DD') through the newest, oldest first, so the
 * newest restatement wins for every date. Use this to rebuild history.
 * Apps Script stops at 6 minutes; if it does, re-run from the last report date in the log.
 */
function backfillFrom(reportDate) {
  return withAlerts_('backfillFrom(' + reportDate + ')', function () {
    var reports = findReportsSince_(shiftDate_(reportDate, -1)).filter(function (r) {
      return r.reportDate >= reportDate;
    });
    if (!reports.length) throw new Error('No reports found from ' + reportDate);
    var results = [];
    reports.forEach(function (r) {
      Logger.log('Backfill: %s (%s)', r.fileName, r.message.getId());
      // force: an older file may overlap newer loaded data; the newer ones are re-loaded after it in this loop.
      results.push(loadReport_(r, { force: true }));
    });
    return results;
  });
}

/** Removes every trigger for runScheduled (duplicates included), then creates one per CONFIG.triggerTimes. */
function installTriggers() {
  var removed = 0;
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === CONFIG.triggerHandler) {
      ScriptApp.deleteTrigger(t);
      removed++;
    }
  });
  CONFIG.triggerTimes.forEach(function (tt) {
    ScriptApp.newTrigger(CONFIG.triggerHandler)
      .timeBased()
      .everyDays(1)
      .atHour(tt.hour)
      .nearMinute(tt.minute)
      .inTimezone(CONFIG.timeZone)
      .create();
  });
  Logger.log('Removed %s trigger(s); created %s for %s (%s).', removed, CONFIG.triggerTimes.length,
    CONFIG.triggerHandler, CONFIG.timeZone);
}

// ---------------------------------------------------------------- Gmail

function baseQuery_() {
  return 'from:' + CONFIG.sender + ' subject:"' + CONFIG.subject + '" has:attachment';
}

/** Newest matching message received in the last lookbackDays, or null. */
function findLatestReport_() {
  var cutoff = new Date(Date.now() - CONFIG.lookbackDays * 24 * 3600 * 1000);
  var reports = searchReports_(baseQuery_() + ' newer_than:' + CONFIG.lookbackDays + 'd').filter(function (r) {
    return r.message.getDate() >= cutoff;
  });
  if (!reports.length) return null;
  reports.sort(function (a, b) { return b.message.getDate() - a.message.getDate(); });
  return reports[0];
}

/** All reports received on/after afterDate ('YYYY-MM-DD'), one per file name, sorted by report date ascending. */
function findReportsSince_(afterDate) {
  var reports = searchReports_(baseQuery_() + ' after:' + afterDate.replace(/-/g, '/'));
  var byFile = {};
  reports.forEach(function (r) {
    var prev = byFile[r.fileName];
    if (!prev || r.message.getDate() > prev.message.getDate()) byFile[r.fileName] = r; // keep newest copy
  });
  return Object.keys(byFile).map(function (k) { return byFile[k]; })
    .sort(function (a, b) { return a.reportDate < b.reportDate ? -1 : a.reportDate > b.reportDate ? 1 : 0; });
}

function searchReports_(query) {
  var out = [];
  for (var start = 0; ; start += 100) {
    var threads = GmailApp.search(query, start, 100);
    threads.forEach(function (thread) {
      thread.getMessages().forEach(function (m) {
        var r = reportFromMessage_(m);
        if (r) out.push(r);
      });
    });
    if (threads.length < 100) break;
  }
  return out;
}

/** {message, attachment, fileName, reportDate} if the message is a Wunderkind pagetype report, else null. */
function reportFromMessage_(message) {
  var from = String(message.getFrom()).toLowerCase();
  var subject = String(message.getSubject()).trim().toLowerCase();
  if (from.indexOf(CONFIG.sender) === -1 || subject !== CONFIG.subject) return null;
  var atts = message.getAttachments({ includeInlineImages: false });
  for (var i = 0; i < atts.length; i++) {
    var m = CONFIG.fileRegex.exec(atts[i].getName());
    if (m) {
      return {
        message: message,
        attachment: atts[i],
        fileName: atts[i].getName(),
        reportDate: m[1] + '-' + m[2] + '-' + m[3]
      };
    }
  }
  return null;
}

/** Validates the header and returns {text, dataRows}. Strips a UTF-8 BOM. */
function readCsv_(attachment) {
  var text = attachment.getDataAsString('UTF-8').replace(/^﻿/, '');
  var lines = text.split(/\r?\n/).filter(function (l) { return l.trim() !== ''; });
  var header = (lines[0] || '').trim().toLowerCase().replace(/"/g, '').replace(/\s*,\s*/g, ',');
  if (header !== CONFIG.expectedHeader) {
    throw new Error('Unexpected CSV header in ' + attachment.getName() + ': "' + lines[0] +
      '". Expected "' + CONFIG.expectedHeader + '". Columns may have changed; nothing loaded.');
  }
  if (lines.length < 2) throw new Error(attachment.getName() + ' has no data rows; nothing loaded.');
  return { text: text, dataRows: lines.length - 1 };
}

// ---------------------------------------------------------------- BigQuery

/**
 * Stage the CSV (WRITE_TRUNCATE, explicit schema) then run LOAD_FROM_STAGE_SQL (guards + delete/insert in a
 * transaction). Returns the summary row.
 */
function loadReport_(found, opts) {
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(5 * 60 * 1000)) throw new Error('Another load is still running (script lock).');
  try {
    var csv = readCsv_(found.attachment);
    Logger.log('Loading %s (message %s, received %s, %s data rows)', found.fileName, found.message.getId(),
      found.message.getDate(), csv.dataRows);

    // 1. Stage.
    var loadJob = BigQuery.Jobs.insert({
      jobReference: { projectId: CONFIG.projectId, location: CONFIG.location },
      configuration: {
        load: {
          destinationTable: { projectId: CONFIG.projectId, datasetId: CONFIG.datasetId, tableId: CONFIG.stageTable },
          schema: { fields: STAGE_SCHEMA },
          sourceFormat: 'CSV',
          skipLeadingRows: 1,
          maxBadRecords: 0,
          writeDisposition: 'WRITE_TRUNCATE',
          createDisposition: 'CREATE_IF_NEEDED'
        }
      }
    }, CONFIG.projectId, Utilities.newBlob(csv.text, 'application/octet-stream'));
    loadJob = waitForJob_(loadJob);
    var staged = Number(loadJob.statistics.load.outputRows);
    if (staged !== csv.dataRows) {
      throw new Error('Staged ' + staged + ' rows but ' + found.fileName + ' has ' + csv.dataRows + ' data rows.');
    }

    // 2. Don't overwrite newer data with an older file unless asked to.
    if (!opts.force) {
      var newer = queryRows_(
        'SELECT MAX(t.source_file) AS newest FROM `' + fq_(CONFIG.targetTable) + '` t ' +
        'WHERE t.date BETWEEN (SELECT MIN(date) FROM `' + fq_(CONFIG.stageTable) + '`) ' +
        'AND (SELECT MAX(date) FROM `' + fq_(CONFIG.stageTable) + '`)', [])[0].newest;
      if (newer && reportDateOf_(newer) > found.reportDate) {
        throw new Error('Refusing to load ' + found.fileName + ': these dates were already loaded from newer file ' +
          newer + '. Use backfillFrom(\'' + found.reportDate + '\') to rebuild in order, or pass force=true. Nothing changed.');
      }
    }

    // 3. Replace the file's date range in one multi-statement job.
    var rows = queryRows_(LOAD_FROM_STAGE_SQL, [
      { name: 'source_file', parameterType: { type: 'STRING' }, parameterValue: { value: found.fileName } }
    ]);
    var summary = rows[0];
    summary.source_file = found.fileName;
    summary.message_id = found.message.getId();
    Logger.log('Loaded: %s', JSON.stringify(summary));
    return summary;
  } finally {
    lock.releaseLock();
  }
}

/** Runs a standard-SQL query (or script) and returns rows as objects keyed by column name. */
function queryRows_(sql, params) {
  var job = BigQuery.Jobs.insert({
    jobReference: { projectId: CONFIG.projectId, location: CONFIG.location },
    configuration: {
      query: {
        query: sql,
        useLegacySql: false,
        parameterMode: params.length ? 'NAMED' : undefined,
        queryParameters: params.length ? params : undefined
      }
    }
  }, CONFIG.projectId);
  job = waitForJob_(job);
  var res = BigQuery.Jobs.getQueryResults(CONFIG.projectId, job.jobReference.jobId, { location: CONFIG.location });
  var fields = (res.schema && res.schema.fields) || [];
  return (res.rows || []).map(function (r) {
    var o = {};
    fields.forEach(function (f, i) { o[f.name] = r.f[i].v; });
    return o;
  });
}

function waitForJob_(job) {
  var ref = job.jobReference;
  var deadline = Date.now() + 5 * 60 * 1000;
  while (job.status.state !== 'DONE') {
    if (Date.now() > deadline) throw new Error('BigQuery job ' + ref.jobId + ' still running after 5 minutes.');
    Utilities.sleep(2000);
    job = BigQuery.Jobs.get(ref.projectId, ref.jobId, { location: ref.location || CONFIG.location });
  }
  if (job.status.errorResult) {
    var details = (job.status.errors || []).map(function (e) { return e.message; }).join(' | ');
    throw new Error('BigQuery job ' + ref.jobId + ' failed: ' + job.status.errorResult.message +
      (details && details !== job.status.errorResult.message ? ' [' + details + ']' : ''));
  }
  return job;
}

// ---------------------------------------------------------------- alerts and helpers

/** Runs fn; on any error emails CONFIG.alertEmail with the message and stack, then rethrows. */
function withAlerts_(label, fn) {
  try {
    return fn();
  } catch (e) {
    var body = 'Wunderkind pagetype loader failed in ' + label + ' at ' +
      Utilities.formatDate(new Date(), CONFIG.timeZone, 'yyyy-MM-dd HH:mm:ss z') + '.\n\n' +
      'Error: ' + (e && e.message ? e.message : e) + '\n\n' +
      'Stack:\n' + (e && e.stack ? e.stack : '(none)') + '\n\n' +
      'Script: https://script.google.com/home/projects/' + ScriptApp.getScriptId() + '/executions\n' +
      'Runbook: wunderkind_pagetype/README.md in on3-data-pipelines';
    try {
      MailApp.sendEmail(CONFIG.alertEmail, '[ALERT] Wunderkind pagetype load failed', body);
    } catch (mailErr) {
      Logger.log('Could not send alert email: %s', mailErr);
    }
    throw e;
  }
}

/** On the afternoon run, warn (not fail) if today's report has not arrived yet. */
function warnIfStale_(found) {
  var now = new Date();
  var hour = Number(Utilities.formatDate(now, CONFIG.timeZone, 'H'));
  var today = Utilities.formatDate(now, CONFIG.timeZone, 'yyyy-MM-dd');
  var received = Utilities.formatDate(found.message.getDate(), CONFIG.timeZone, 'yyyy-MM-dd');
  if (hour >= CONFIG.staleWarnAfterHour && received < today) {
    MailApp.sendEmail(CONFIG.alertEmail, '[WARN] Wunderkind pagetype report not received today',
      'No "' + CONFIG.subject + '" email from ' + CONFIG.sender + ' has arrived today (' + today + ').\n' +
      'The newest one, ' + found.fileName + ' received ' + received + ', was (re)loaded instead, so the data is a day behind.\n' +
      'If it arrives later, the next run picks it up, or run runScheduled() by hand.');
  }
}

function fq_(table) {
  return CONFIG.projectId + '.' + CONFIG.datasetId + '.' + table;
}

function reportDateOf_(fileName) {
  var m = CONFIG.fileRegex.exec(fileName);
  return m ? m[1] + '-' + m[2] + '-' + m[3] : '';
}

function shiftDate_(ymd, days) {
  var p = ymd.split('-');
  var d = new Date(Date.UTC(Number(p[0]), Number(p[1]) - 1, Number(p[2]) + days));
  return Utilities.formatDate(d, 'UTC', 'yyyy-MM-dd');
}
