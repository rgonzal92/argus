namespace Atlas.Gateway.Clients;

public class DeviceServiceClient
{
    private readonly HttpClient _http;

    public DeviceServiceClient(HttpClient http) => _http = http;

    public Task<IReadOnlyList<Unit>> ListUnitsAsync(string organizationId, string? search)
        => _http.GetFromJsonAsync<IReadOnlyList<Unit>>($"/api/units?organizationId={organizationId}&search={search}");

    public Task<Unit?> GetUnitAsync(string id) => _http.GetFromJsonAsync<Unit>($"/api/units/{id}");

    public Task<ZoneReportStats> GetZoneReportStatsAsync(string organizationId)
        => _http.GetFromJsonAsync<ZoneReportStats>($"/api/zone-reports/stats?organizationId={organizationId}");

    public async Task<UnitCheck> CreateUnitCheckAsync(string unitId, string note)
    {
        var response = await _http.PostAsJsonAsync($"/api/units/{unitId}/checks", new { note });
        return await response.Content.ReadFromJsonAsync<UnitCheck>();
    }

    public async Task<Unit> UpdateUnitSettingsAsync(string unitId, int? airflowLimit, int? fanSpeed)
    {
        var response = await _http.PutAsJsonAsync($"/api/units/{unitId}/settings", new { airflowLimit, fanSpeed });
        return await response.Content.ReadFromJsonAsync<Unit>();
    }

    public async Task<DiagnosticsResult> RunUnitDiagnosticsAsync(string unitId, int depth)
    {
        var response = await _http.PostAsJsonAsync($"/api/units/{unitId}/diagnostics", new { depth });
        return await response.Content.ReadFromJsonAsync<DiagnosticsResult>();
    }

    public async Task<Unit> CreateUnitAsync(string organizationId, string name)
    {
        var response = await _http.PostAsJsonAsync($"/api/units?organizationId={organizationId}", new { name });
        return await response.Content.ReadFromJsonAsync<Unit>();
    }

    public async Task<bool> DeleteUnitAsync(string id)
        => (await _http.DeleteAsync($"/api/units/{id}")).IsSuccessStatusCode;

    public async Task<bool> DeleteUnitCheckAsync(string id)
        => (await _http.DeleteAsync($"/api/unit-checks/{id}")).IsSuccessStatusCode;
}
