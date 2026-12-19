$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:9000'
$guid = '0d8bda67-9326-4c3a-8ce4-8c60862bbd4a'
$expectedGstin = '32AAAFX2362C1ZP'

function Export-Xml($body) {
    $res = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -ContentType 'application/xml' -Body $body -TimeoutSec 60
    return [xml]$res.Content.Replace('&#4;', ' ')
}

$companyBody = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12ICompanies</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME="R12ICompanies" ISMODIFY="No"><TYPE>Company</TYPE><NATIVEMETHOD>Name</NATIVEMETHOD><NATIVEMETHOD>GUID</NATIVEMETHOD></COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>'
$companies = Export-Xml $companyBody
$matched = @($companies.SelectNodes('//COMPANY[NAME and GUID]') | Where-Object {
    $_.SelectSingleNode('NAME').InnerText -eq 'Stock_flow' -and $_.SelectSingleNode('GUID').InnerText -eq $guid
})
if ($matched.Count -ne 1) { throw 'Local Tally company GUID verification failed.' }
Write-Output "Verified local company: Stock_flow ($guid)"

$object = { param($idType, $idValue, $fetch) '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Object</TYPE><SUBTYPE>Company</SUBTYPE><ID TYPE="' + $idType + '">' + $idValue + '</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><FETCHLIST>' + $fetch + '</FETCHLIST></DESC></BODY></ENVELOPE>' }

$gstMethods = @('GSTIN', 'CMPGSTIN', 'GSTREGISTRATIONNUMBER', 'GSTREGISTRATIONTYPE',
    'GSTREGISTRATION.LIST', 'GSTREGISTRATION.LIST.*', 'GSTREGISTRATION.LIST.GSTIN',
    'GSTREGISTRATION.LIST.STATE', 'GSTREGISTRATION.LIST.REGISTRATIONTYPE',
    'GSTREGISTRATION.LIST.EFFECTIVEFROM', 'GSTREGISTRATION.LIST.EFFECTIVETO',
    'GSTREGISTRATION.LIST.ISACTIVE', 'GSTREGISTRATION.LIST.APPLICABLEFROM',
    'GSTRegistrationDetails', 'GSTRegistrations', 'GSTRegistration', 'State')
$native = ($gstMethods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
$companyCollection = "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12ICompanyGst</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME=`"R12ICompanyGst`" ISMODIFY=`"No`"><TYPE>Company</TYPE>$native</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"

$requests = @(
    @('object-company-name-all', (& $object 'Name' 'Stock_flow' '<FETCH>*</FETCH>')),
    @('object-company-guid-all', (& $object 'GUID' $guid '<FETCH>*</FETCH>')),
    @('object-company-gstlist', (& $object 'Name' 'Stock_flow' '<FETCH>GSTREGISTRATION.LIST</FETCH><FETCH>GSTREGISTRATION.LIST.*</FETCH>')),
    @('collection-company-gst', $companyCollection),
    @('data-gst-registration', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE><ID>GST Registration</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES></DESC></BODY></ENVELOPE>'),
    @('data-gst-registrations', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE><ID>GST Registrations</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES></DESC></BODY></ENVELOPE>'),
    @('data-company-gst-details', '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Data</TYPE><ID>Company GST Details</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES></DESC></BODY></ENVELOPE>')
)

foreach ($entry in $requests) {
    try {
        $doc = Export-Xml $entry[1]
        $companyNode = $doc.SelectSingleNode('//COMPANY')
        Write-Output "$($entry[0]): company_found=$([bool]$companyNode)"
        $gstNodes = @($doc.SelectNodes('//*') | Where-Object {
            $_.LocalName -match 'GST|REGISTRATION' -and $_.ChildNodes.Count -eq 1 -and $_.FirstChild.NodeType -eq 'Text'
        })
        foreach ($node in $gstNodes) {
            Write-Output "  $($node.LocalName)=$($node.InnerText.Trim())"
        }
        $path = @($doc.SelectNodes('//*') | Where-Object { $_.InnerText.Trim() -eq $expectedGstin })
        if ($path.Count -gt 0) {
            Write-Output "  expected_gstin_found_in_nodes=$($path.Count) first=$($path[0].LocalName) parent=$($path[0].ParentNode.LocalName)"
        }
        if ($companyNode) {
            $tags = @($companyNode.SelectNodes('.//*') | ForEach-Object { $_.LocalName } | Select-Object -Unique)
            Write-Output "  company_tags=$($tags -join ', ')"
        } elseif ($gstNodes.Count -eq 0) {
            $text = $doc.OuterXml
            Write-Output "  response=$($text.Substring(0, [Math]::Min(300, $text.Length)))"
        }
    } catch {
        Write-Output "$($entry[0]): error=$($_.Exception.Message)"
    }
}

$odbc = [System.Data.Odbc.OdbcConnection]::new('DSN=TallyODBC64_9000')
try {
    $odbc.Open()
    foreach ($field in @('$GSTIN', '$CMPGSTIN', '$GSTREGISTRATIONNUMBER', '$GSTREGISTRATIONTYPE', '$GSTREGISTRATIONDETAILS', '$STATE')) {
        try {
            $command = $odbc.CreateCommand()
            $command.CommandText = 'SELECT $Name, ' + $field + ' FROM Company'
            $rows = $command.ExecuteReader()
            while ($rows.Read()) {
                if ($rows.GetValue(0).ToString() -eq 'Stock_flow') {
                    Write-Output "ODBC Company $field=$($rows.GetValue(1))"
                }
            }
            $rows.Close()
        } catch {
            Write-Output "ODBC Company $field unavailable ($($_.Exception.GetType().Name))"
        }
    }
    foreach ($table in @('GSTRegistration', 'GSTRegistrations', 'GSTREGISTRATION', 'TaxRegistration')) {
        try {
            $command = $odbc.CreateCommand()
            $command.CommandText = 'SELECT * FROM ' + $table
            $rows = $command.ExecuteReader()
            $cols = $rows.FieldCount
            $names = @(0..($cols - 1) | ForEach-Object { $rows.GetName($_) })
            Write-Output "ODBC table $table cols=$($names -join ',')"
            while ($rows.Read()) {
                $values = @(0..($cols - 1) | ForEach-Object {
                    if ($rows.IsDBNull($_)) { '' } else { $rows.GetValue($_) }
                })
                Write-Output "  row=$($values -join '|')"
            }
            $rows.Close()
        } catch {
            Write-Output "ODBC table $table unavailable ($($_.Exception.GetType().Name))"
        }
    }
} finally { $odbc.Close() }
