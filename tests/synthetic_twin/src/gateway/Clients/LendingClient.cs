namespace Toolshed.Gateway.Clients;

public class LendingClient
{
    private readonly HttpClient _http;

    public LendingClient(HttpClient http) => _http = http;

    public Task<IReadOnlyList<Item>> ListItemsAsync(string branch, string? filter)
        => _http.GetFromJsonAsync<IReadOnlyList<Item>>($"/api/items?branch={branch}&filter={filter}");

    public Task<Item?> GetItemAsync(string id) => _http.GetFromJsonAsync<Item>($"/api/items/{id}");

    public Task<DashboardStats> GetStatsAsync(string branch) => _http.GetFromJsonAsync<DashboardStats>($"/api/stats?branch={branch}");

    public async Task<Reservation> CreateReservationAsync(string itemId, string? memberId, int days)
    {
        var response = await _http.PostAsJsonAsync($"/api/items/{itemId}/reservations", new { memberId, days });
        return await response.Content.ReadFromJsonAsync<Reservation>();
    }

    public async Task<LoanLimits> UpdateLoanLimitsAsync(string? itemId, int maxLoans, int loanDays)
    {
        var response = await _http.PutAsJsonAsync($"/api/items/{itemId}/limits", new { maxLoans, loanDays });
        return await response.Content.ReadFromJsonAsync<LoanLimits>();
    }

    public async Task<RepairTicket> RequestRepairAsync(string? itemId, string note)
    {
        var response = await _http.PostAsJsonAsync($"/api/items/{itemId}/repairs", new { note });
        return await response.Content.ReadFromJsonAsync<RepairTicket>();
    }

    public async Task<Item> CreateItemAsync(string branch, string name)
    {
        var response = await _http.PostAsJsonAsync($"/api/items?branch={branch}", new { name });
        return await response.Content.ReadFromJsonAsync<Item>();
    }

    public async Task<bool> DeleteItemAsync(string branch, string id)
        => (await _http.DeleteAsync($"/api/items/{id}?branch={branch}")).IsSuccessStatusCode;

    public async Task<bool> DeleteReservationAsync(string id)
        => (await _http.DeleteAsync($"/api/reservations/{id}")).IsSuccessStatusCode;
}
