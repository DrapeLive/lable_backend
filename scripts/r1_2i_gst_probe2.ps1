$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:9000'
$guid = '0d8bda67-9326-4c3a-8ce4-8c60862bbd4a'
$outDir = Join-Path $PSScriptRoot '..\manual_verification'

function Export-Xml($body, $name) {
    $res = Invoke-WebRequest -UseBasicParsing -Uri $url -Method Post -ContentType 'application/xml' -Body $body -TimeoutSec 60
    $res.Content | Set-Content -Encoding UTF8 (Join-Path $outDir "r1_2i_$name.xml")
    return [xml]$res.Content.Replace('&#4;', ' ')
}

$companyBody = '<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12ICompanies</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME="R12ICompanies" ISMODIFY="No"><TYPE>Company</TYPE><NATIVEMETHOD>Name</NATIVEMETHOD><NATIVEMETHOD>GUID</NATIVEMETHOD></COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>'
$companies = Export-Xml $companyBody 'companies'
$matched = @($companies.SelectNodes('//COMPANY[NAME and GUID]') | Where-Object {
    $_.SelectSingleNode('NAME').InnerText -eq 'Stock_flow' -and $_.SelectSingleNode('GUID').InnerText -eq $guid
})
if ($matched.Count -ne 1) { throw 'Local Tally company GUID verification failed.' }
Write-Output "Verified local company: Stock_flow ($guid)"

$methods = @('Name', 'GSTRegNumber', 'StateName', 'GSTRegistrationDetails',
    'GSTRegistrationDetails.LIST', 'GSTRegistrationDetails.LIST.FromDate',
    'GSTRegistrationDetails.LIST.RegistrationType', 'GSTRegistrationDetails.LIST.State',
    'GSTRegistrationDetails.LIST.IsInactive', 'GSTRegistrationDetails.LIST.GSTR1Periodicity')
$native = ($methods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
$taxUnit = "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12ITaxUnits</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME=`"R12ITaxUnits`" ISMODIFY=`"No`"><TYPE>TaxUnit</TYPE>$native</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"

$companyMethods = @('Name', 'GUID', 'CMPGSTIN', 'CMPGSTState', 'CMPGSTRegistrationType', 'StateName')
$companyNative = ($companyMethods | ForEach-Object { "<NATIVEMETHOD>$_</NATIVEMETHOD>" }) -join ''
$companyGst = "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE><ID>R12ICompanyGst</ID></HEADER><BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>`$`$SysName:XML</SVEXPORTFORMAT><SVCURRENTCOMPANY>Stock_flow</SVCURRENTCOMPANY></STATICVARIABLES><TDL><TDLMESSAGE><COLLECTION NAME=`"R12ICompanyGst`" ISMODIFY=`"No`"><TYPE>Company</TYPE>$companyNative</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"

foreach ($entry in @(@('taxunits', $taxUnit), @('company-gst', $companyGst))) {
    try {
        $doc = Export-Xml $entry[1] $entry[0]
        $nodes = @($doc.SelectNodes('//*') | Where-Object {
            $_.ChildNodes.Count -eq 1 -and $_.FirstChild.NodeType -eq 'Text' -and
            $_.LocalName -match 'GST|REGISTRATION|STATE|INACTIVE|PERIODICITY|FROMDATE|NAME'
        })
        Write-Output "$($entry[0]): text_nodes=$($nodes.Count)"
        foreach ($node in $nodes | Select-Object -First 80) {
            Write-Output "  $($node.LocalName)=$($node.InnerText.Trim())"
        }
        if ($entry[0] -eq 'taxunits') {
            $tags = @($doc.SelectNodes('//*') | ForEach-Object { $_.LocalName } | Select-Object -Unique)
            Write-Output "  tags=$($tags -join ', ')"
        }
    } catch {
        Write-Output "$($entry[0]): error=$($_.Exception.Message)"
    }
}
