namespace Toolshed.Lending.Controllers;

[ApiController]
[Route("api/items")]
public class ItemsController : ControllerBase
{
    private readonly IMediator _mediator;

    public ItemsController(IMediator mediator) => _mediator = mediator;

    [HttpGet]
    public Task<IActionResult> List(string branch, string? filter) => Task.FromResult<IActionResult>(Ok());

    [HttpGet("{id}")]
    public IActionResult Get(string id) => Ok();

    [HttpPost]
    [Authorize(Roles = "admin")]
    public IActionResult Create(string branch, ItemBody body) => Ok();

    [HttpDelete("{id}")]
    [Authorize(Roles = "admin")]
    public IActionResult Delete(string id, string branch) => NoContent();

    [HttpPost("{id}/reservations")]
    public async Task<IActionResult> Reserve(string id, ReserveBody body)
        => Ok(await _mediator.Send(new CreateReservationCommand(id, body.MemberId, body.Days)));

    [HttpPut("{id:guid}/limits")]
    public async Task<IActionResult> UpdateLimits(string id, LimitsBody body)
        => Ok(await _mediator.Send(new UpdateLoanLimitsCommand(id, body.MaxLoans, body.LoanDays)));

    [HttpPost("{id}/repairs")]
    [Authorize(Roles = "staff")]
    public async Task<IActionResult> RequestRepair(string id, RepairBody body)
    {
        await _mediator.Send(new RequestRepairCommand(id, body.Note));
        return Accepted();
    }
}
