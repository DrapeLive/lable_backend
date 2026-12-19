$ErrorActionPreference = 'Stop'
$methods = @('NAME', 'GUID', 'NUMBERINGMETHOD', 'ISINVENTORYVOUCHER')
$native = ($methods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
$body = @"
<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>StockFlowVoucherTypes</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME="StockFlowVoucherTypes" ISMODIFY="No"><TYPE>VoucherType</TYPE>$native</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>
"@
$response = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:9000' -Method Post -ContentType 'application/xml' -Body $body -TimeoutSec 60
$response.Content | Out-File -Encoding utf8 "$PSScriptRoot\..\manual_verification\r1_2d_voucher_types_export.xml"
Write-Output "bytes=$($response.RawContentLength)"
Select-String -Path "$PSScriptRoot\..\manual_verification\r1_2d_voucher_types_export.xml" -Pattern 'NAME="Sales"|ISINVENTORYVOUCHER' | ForEach-Object { $_.Line.Trim() } | Select-Object -First 40
