namespace Toolshed.Gateway.Resolvers;

[ExtendObjectType("Mutation")]
public class CatalogMutations
{
    private readonly LendingClient _lending;

    public CatalogMutations(LendingClient lending) => _lending = lending;

    public async Task<Reservation> ReserveItemAsync(ReserveItemInput input)
    {
        if (input.Days <= 0) throw new GraphQLException("days must be positive");
        return await _lending.CreateReservationAsync(input.ItemId, input.MemberId, input.Days);
    }

    public Task<LoanLimits> UpdateLoanLimitsAsync(UpdateLoanLimitsInput input)
        => _lending.UpdateLoanLimitsAsync(input.ItemId, input.MaxLoans, input.LoanDays);

    [Authorize(Roles = "staff")]
    public Task<RepairTicket> RequestRepairAsync(RequestRepairInput input) => _lending.RequestRepairAsync(input.ItemId, input.Note);

    public Task<bool> DeleteReservationAsync(string id) => _lending.DeleteReservationAsync(id);

    [Authorize(Roles = "admin")]
    public Task<Item> CreateItemAsync(string branch, CreateItemInput input) => _lending.CreateItemAsync(branch, input.Name);

    [Authorize(Roles = "admin")]
    public Task<bool> DeleteItemAsync(string branch, string id) => _lending.DeleteItemAsync(branch, id);
}
