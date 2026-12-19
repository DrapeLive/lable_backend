$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:9000'
$guid = '0d8bda67-9326-4c3a-8ce4-8c60862bbd4a'

function Export-Xml($body) {
    $res = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -ContentType 'application/xml' -Body $body -TimeoutSec 60
    return [xml]$res.Content.Replace('&#4;', ' ')
}

$companyBody = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12HCompanies</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME="R12HCompanies" ISMODIFY="No"><TYPE>Company</TYPE><NATIVEMETHOD>Name</NATIVEMETHOD><NATIVEMETHOD>GUID</NATIVEMETHOD></COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>'
$companies = Export-Xml $companyBody
$matched = @($companies.SelectNodes('//COMPANY[NAME and GUID]') | Where-Object {
    $_.SelectSingleNode('NAME').InnerText -eq 'Stock_flow' -and $_.SelectSingleNode('GUID').InnerText -eq $guid
})
if ($matched.Count -ne 1) { throw 'Local Tally company GUID verification failed.' }
Write-Output "Verified local company: Stock_flow ($guid)"

$methods = @('NAME', 'GUID', 'PARENT', 'VOUCHERTYPENAME', 'NUMBERINGMETHOD', 'NUMBERINGSTYLE',
    'VOUCHERNUMBERING.LIST', 'VOUCHERNUMBERING.LIST.NUMBERINGMETHOD',
    'VOUCHERNUMBERING.LIST.RENUMBERINGMETHOD', 'VOUCHERNUMBERING.LIST.EFFECTIVEFROM',
    'NUMBERINGDETAILS.LIST', 'NUMBERINGDETAILS.LIST.NUMBERINGMETHOD',
    'VCHNUMBERING.LIST', 'VCHNUMBERING.LIST.NUMBERINGMETHOD')
$native = ($methods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
$collection = "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12HVoucherTypes</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME=`"R12HVoucherTypes`" ISMODIFY=`"No`"><TYPE>VoucherType</TYPE>$native</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"

$objectGuid = '0d8bda67-9326-4c3a-8ce4-8c60862bbd4a-000000fb'
$objectByGuid = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><SUBTYPE>VoucherType</SUBTYPE><ID TYPE="GUID">' + $objectGuid + '</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST><FETCH>*</FETCH></FETCHLIST></DESC></BODY></ENVELOPE>'
$objectByName = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><SUBTYPE>VoucherType</SUBTYPE><ID TYPE="Name">Gst Sale</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST><FETCH>*</FETCH></FETCHLIST></DESC></BODY></ENVELOPE>'
$voucherTypesReport = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE><ID>Voucher Types</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES></DESC></BODY></ENVELOPE>'

$requests = @(
    @('collection-expanded', $collection),
    @('object-VoucherType', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><ID TYPE="VoucherType" NAME="Gst Sale"></ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST><FETCH>*</FETCH></FETCHLIST></DESC></BODY></ENVELOPE>'),
    @('object-Voucher-Type', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><ID TYPE="Voucher Type" NAME="Gst Sale"></ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST><FETCH>*</FETCH></FETCHLIST></DESC></BODY></ENVELOPE>'),
    @('object-subtype-VoucherType', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><SUBTYPE>VoucherType</SUBTYPE><ID>Gst Sale</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST><FETCH>*</FETCH></FETCHLIST></DESC></BODY></ENVELOPE>'),
    @('object-subtype-Voucher-Type', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><SUBTYPE>Voucher Type</SUBTYPE><ID>Gst Sale</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST><FETCH>*</FETCH></FETCHLIST></DESC></BODY></ENVELOPE>'),
    @('object-guid', $objectByGuid),
    @('object-name', $objectByName),
    @('report-voucher-types', $voucherTypesReport)
)
foreach ($entry in $requests) {
    try {
        $doc = Export-Xml $entry[1]
        $voucherTypes = @($doc.SelectNodes('//VOUCHERTYPE') | Where-Object { $_.GetAttribute('NAME') -eq 'Gst Sale' })
        Write-Output "$($entry[0]): voucher_type_count=$($voucherTypes.Count)"
        foreach ($voucherType in $voucherTypes) {
            Write-Output "  guid=$($voucherType.SelectSingleNode('GUID').InnerText)"
            if ($entry[0] -eq 'object-name') {
                Write-Output "  tags=$((@($voucherType.SelectNodes('.//*') | ForEach-Object { $_.LocalName } | Select-Object -Unique) -join ', '))"
            }
            foreach ($node in $voucherType.SelectNodes('.//*') | Where-Object { $_.LocalName -match 'NUMBER|RENUM|PARENT|ACTIVE' -and $_.ChildNodes.Count -eq 1 -and $_.FirstChild.NodeType -eq 'Text' }) {
                Write-Output "  $($node.LocalName)=$($node.InnerText.Trim())"
            }
        }
        if ($voucherTypes.Count -eq 0) {
            $errorNode = $doc.SelectSingleNode('//LINEERROR | //STATUS | //ERROR | //DESC')
            $text = if ($errorNode) { $errorNode.InnerText.Trim() } else { $doc.OuterXml }
            Write-Output "  response=$($text.Substring(0, [Math]::Min(400, $text.Length)))"
        }
    } catch {
        Write-Output "$($entry[0]): error=$($_.Exception.Message)"
    }
}

$odbc = [System.Data.Odbc.OdbcConnection]::new('DSN=TallyODBC64_9000')
try {
    $odbc.Open()
    foreach ($field in @('$NUMBERINGMETHOD', '$VCHNUMBERINGMETHOD', '$NUMBERINGSTYLE', '$PARENT', '$ISACTIVE')) {
        try {
            $command = $odbc.CreateCommand()
            $command.CommandText = 'SELECT $Name, ' + $field + ' FROM VoucherType'
            $rows = $command.ExecuteReader()
            while ($rows.Read()) {
                if ($rows.GetValue(0).ToString() -eq 'Gst Sale') {
                    Write-Output "ODBC Gst Sale $field=$($rows.GetValue(1))"
                }
            }
            $rows.Close()
        } catch {
            Write-Output "ODBC Gst Sale $field unavailable ($($_.Exception.GetType().Name))"
        }
    }
} finally { $odbc.Close() }
