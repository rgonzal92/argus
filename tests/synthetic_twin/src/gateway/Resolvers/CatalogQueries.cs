namespace Toolshed.Gateway.Resolvers;

[ExtendObjectType("Query")]
public class CatalogQueries
{
    public Task<IReadOnlyList<Item>> GetItemsAsync(string branch, string? filter, [Service] LendingClient lending)
        => lending.ListItemsAsync(branch, filter);

    public Task<Item?> GetItem(string id, [Service] LendingClient lending) => lending.GetItemAsync(id);

    public Task<DashboardStats> GetDashboardStatsAsync(string branch, [Service] LendingClient lending)
        => lending.GetStatsAsync(branch);
}
