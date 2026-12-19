$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:9000'
$outDir = Join-Path $PSScriptRoot '..\manual_verification'
$report = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE><ID>Company GST Details</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES></DESC></BODY></ENVELOPE>'
$res = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -ContentType 'application/xml' -Body $report -TimeoutSec 60
$res.Content | Set-Content -Encoding UTF8 (Join-Path $outDir 'r1_2i_company_gst_details.xml')
Write-Output $res.Content
