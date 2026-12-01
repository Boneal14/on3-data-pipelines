-- Seed / top up wunderkind.pagetype_site_map with a DRAFT row for every pagetype in daily_pagetype_revenue
-- that is not mapped yet. Existing rows (including human edits) are never changed. Safe to re-run any time
-- new pagetypes appear (see checks/unmapped_pagetypes.sql).
--
-- How rows are classified:
--   rule              Generic page types and On3 national sections we were told about. needs_review = FALSE.
--   site_name_exact   pagetype matches exactly one live db_main.Site (Type Team / HighSchool) by name or
--                     URL path, after lowercasing and dropping everything but a-z0-9
--                     (e.g. inside_carolina = "Inside Carolina", goblackknightscom = "GoBlackKnights.com").
--                     needs_review = FALSE for school team sites and high-school sites.
--   site_name_exact + needs_review   matched a Site with Type = Team but no school organization
--                     (Softball America, Field of 68, JCGridiron): name filled, group left for a human.
--   ambiguous         matches more than one Site (e.g. ksr = "KSR" and "KSR+"). Nothing filled.
--   unmatched         no confident match. Nothing filled; review_note says what it looks like.
-- Nothing is guessed: site_group stays NULL (view shows UNMAPPED) unless the rule or match is certain.

MERGE `ga4-on3-media.wunderkind.pagetype_site_map` T
USING (
  WITH pagetypes AS (
    SELECT DISTINCT pagetype FROM `ga4-on3-media.wunderkind.daily_pagetype_revenue`
  ),
  rules AS (
    SELECT * FROM UNNEST([
      STRUCT('article' AS pagetype, 'Article (no site)' AS site_name, 'Unattributed' AS site_group),
      ('unknown',  'Unknown (no site)',  'Unattributed'),
      ('home',     'Home (no site)',     'Unattributed'),
      ('category', 'Category (no site)', 'Unattributed'),
      ('news',                  'On3 News',              'On3 National'),
      ('college_team_database', 'College Team Database', 'On3 National'),
      ('nascar',                'NASCAR',                'On3 National'),
      ('transferportal',        'Transfer Portal',       'On3 National'),
      ('nil',                   'NIL',                   'On3 National'),
      ('recruits',              'Recruits',              'On3 National'),
      ('rankings',              'Rankings',              'On3 National'),
      ('rivals',                'Rivals',                'Rivals'),
      ('highschool',            'High School',           'High School')
    ])
  ),
  sites AS (
    SELECT Key, Name, Type, OrganizationName,
      REGEXP_REPLACE(LOWER(Name), r'[^a-z0-9]', '') AS norm_name,
      REGEXP_REPLACE(LOWER(REGEXP_EXTRACT(Url, r'([^/]+)$')), r'[^a-z0-9]', '') AS norm_url
    FROM `ga4-on3-media.db_main.Site`
    WHERE Live AND Type IN ('Team', 'HighSchool') AND Name != 'Removed'
  ),
  matches AS (
    SELECT p.pagetype,
      ARRAY_AGG(DISTINCT FORMAT('%s|%d|%s|%s', s.Name, s.Key, s.Type, IFNULL(s.OrganizationName, ''))) AS cands
    FROM pagetypes p
    JOIN sites s
      ON REGEXP_REPLACE(p.pagetype, r'[^a-z0-9]', '') IN (s.norm_name, s.norm_url)
    GROUP BY p.pagetype
  ),
  schools AS (  -- hint only: pagetype equals a school name in db_main.Site (OrganizationName / channel)
    SELECT DISTINCT REGEXP_REPLACE(LOWER(OrganizationName), r'[^a-z0-9]', '') AS norm_org, OrganizationName
    FROM `ga4-on3-media.db_main.Site` WHERE OrganizationName IS NOT NULL
  )
  SELECT
    p.pagetype,
    CASE
      WHEN r.pagetype IS NOT NULL THEN r.site_name
      WHEN ARRAY_LENGTH(m.cands) = 1 THEN SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(0)]
    END AS site_name,
    CASE
      WHEN r.pagetype IS NOT NULL THEN r.site_group
      WHEN ARRAY_LENGTH(m.cands) = 1 AND SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(2)] = 'HighSchool' THEN 'High School'
      WHEN ARRAY_LENGTH(m.cands) = 1 AND SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(3)] != '' THEN 'Team Site'
    END AS site_group,
    IF(ARRAY_LENGTH(m.cands) = 1 AND r.pagetype IS NULL,
       CAST(SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(1)] AS INT64), NULL) AS site_key,
    CASE
      WHEN r.pagetype IS NOT NULL THEN 'rule'
      WHEN ARRAY_LENGTH(m.cands) = 1 THEN 'site_name_exact'
      WHEN ARRAY_LENGTH(m.cands) > 1 THEN 'ambiguous'
      ELSE 'unmatched'
    END AS match_method,
    NOT COALESCE(r.pagetype IS NOT NULL
         OR (ARRAY_LENGTH(m.cands) = 1 AND (SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(2)] = 'HighSchool'
                                            OR SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(3)] != '')), FALSE) AS needs_review,
    CASE
      WHEN r.pagetype IS NOT NULL THEN NULL
      WHEN ARRAY_LENGTH(m.cands) > 1 THEN CONCAT('Matches several db_main.Site rows (Name|Key|Type|Org): ', ARRAY_TO_STRING(m.cands, '; '))
      WHEN ARRAY_LENGTH(m.cands) = 1 AND SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(2)] = 'Team' AND SPLIT(m.cands[OFFSET(0)], '|')[OFFSET(3)] = ''
        THEN 'Matched a db_main.Site row with Type=Team but no school organization; choose site_group.'
      WHEN ARRAY_LENGTH(m.cands) = 1 THEN NULL
      WHEN p.pagetype = '5goats_pro' THEN 'Probably 5GOATs (db_main.Site Key 397, /pro, Type National), name does not match exactly. Confirm site_name and site_group.'
      WHEN p.pagetype = 'message_boards_all_sites' THEN 'Message boards across all sites; not one site. Decide site_group (Unattributed?).'
      WHEN sc.OrganizationName IS NOT NULL THEN CONCAT('Looks like a school name (', sc.OrganizationName, '), not a team-site brand. No db_main.Site match.')
      ELSE 'No db_main.Site match.'
    END AS review_note
  FROM pagetypes p
  LEFT JOIN rules r USING (pagetype)
  LEFT JOIN matches m USING (pagetype)
  LEFT JOIN (SELECT norm_org, ANY_VALUE(OrganizationName) AS OrganizationName FROM schools GROUP BY 1) sc
    ON sc.norm_org = REGEXP_REPLACE(p.pagetype, r'[^a-z0-9]', '')
) S
ON T.pagetype = S.pagetype
WHEN NOT MATCHED THEN
  INSERT (pagetype, site_name, site_group, site_key, match_method, needs_review, review_note, updated_at)
  VALUES (S.pagetype, S.site_name, S.site_group, S.site_key, S.match_method, S.needs_review, S.review_note, CURRENT_TIMESTAMP());
