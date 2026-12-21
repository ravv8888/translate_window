param(
    [string]$Url = "http://localhost:8000"
)

$body = @{
    language_from = "en"
    language_to   = "pl"
    text          = "Hello world! It is a nice day!"
    something     = "to pole pozostanie nie zmienione w odpowiedzi"
} | ConvertTo-Json -Compress

$bytes = [System.Text.Encoding]::UTF8.GetBytes($body)

$resp = Invoke-WebRequest -Uri "$Url/translate" -Method Post `
    -ContentType "application/json; charset=utf-8" `
    -Body $bytes -UseBasicParsing

# Decode the response as UTF-8 so Polish characters display correctly
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[System.Text.Encoding]::UTF8.GetString($resp.RawContentStream.ToArray())
