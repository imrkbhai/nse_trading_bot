<#
Run Vibe-Trading (HKUDS/Vibe-Trading, installed in its own venv).

  .\vibe_trading.ps1 run -p "Backtest a RELIANCE.NS 20/50 moving-average crossover for 2024"
  .\vibe_trading.ps1 alpha list
  .\vibe_trading.ps1 serve --port 8899      # web UI at http://127.0.0.1:8899

Model (settings live in this process only; no .env file is written):
  default            local Ollama qwen2.5:7b (free; pull with `ollama pull qwen2.5:7b`)
  $env:VIBE_MODEL    any other Ollama model
  $env:VIBE_PROVIDER = "gemini"   use Gemini; needs GEMINI_API_KEY in your user environment
                                   (set it once with: setx GEMINI_API_KEY "<your key>", then open a new terminal)
                                   model defaults to gemini-2.5-flash, override with $env:VIBE_MODEL
#>
$venv = Join-Path $HOME "vibe-trading\.venv\Scripts\vibe-trading.exe"
if (-not (Test-Path $venv)) {
    Write-Error "Vibe-Trading is not installed. Run: python -m venv $HOME\vibe-trading\.venv; $HOME\vibe-trading\.venv\Scripts\python.exe -m pip install vibe-trading-ai"
    exit 1
}

if ($env:VIBE_PROVIDER -eq "gemini") {
    if (-not $env:GEMINI_API_KEY) {
        Write-Error "GEMINI_API_KEY is not set. Run: setx GEMINI_API_KEY ""<your key>"" and open a new terminal."
        exit 1
    }
    $env:LANGCHAIN_PROVIDER = "gemini"
    $env:LANGCHAIN_MODEL_NAME = if ($env:VIBE_MODEL) { $env:VIBE_MODEL } else { "gemini-2.5-flash" }
    $env:GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
} else {
    $env:LANGCHAIN_PROVIDER = "ollama"
    $env:LANGCHAIN_MODEL_NAME = if ($env:VIBE_MODEL) { $env:VIBE_MODEL } else { "qwen2.5:7b" }
    $env:OLLAMA_BASE_URL = "http://localhost:11434"
}
$env:LANGCHAIN_TEMPERATURE = "0.0"
$env:TIMEOUT_SECONDS = "300"
$env:PYTHONIOENCODING = "utf-8"

# The corporate proxy re-signs HTTPS; trust the Windows certificate store instead of disabling verification.
$bundle = Join-Path $HOME "vibe-trading\windows-ca-bundle.pem"
if (Test-Path $bundle) {
    $env:SSL_CERT_FILE = $bundle
    $env:REQUESTS_CA_BUNDLE = $bundle
    $env:CURL_CA_BUNDLE = $bundle
}

& $venv @args
exit $LASTEXITCODE
