namespace Atlas.DeviceService.Controllers;

[ApiController]
[Route("api/units")]
public class UnitsController : ControllerBase
{
    private readonly IMediator _mediator;

    public UnitsController(IMediator mediator) => _mediator = mediator;

    [HttpGet]
    public Task<IActionResult> List(string organizationId, string? search) => Task.FromResult<IActionResult>(Ok());

    [HttpGet("{id}")]
    public IActionResult Get(string id) => Ok();

    [HttpPost]
    [Authorize(Roles = "admin")]
    public IActionResult Create(string organizationId, UnitBody body) => Ok();

    [HttpDelete("{id}")]
    [Authorize(Roles = "admin")]
    public IActionResult Delete(string id) => NoContent();

    [HttpPost("{id}/checks")]
    public async Task<IActionResult> ScheduleCheck(string id, CheckBody body)
        => Ok(await _mediator.Send(new CreateUnitCheckCommand(id, body.Note)));

    [HttpPut("{id:guid}/settings")]
    public async Task<IActionResult> UpdateSettings(string id, SettingsBody body)
        => Ok(await _mediator.Send(new UpdateUnitSettingsCommand(id, body.AirflowLimit, body.FanSpeed)));

    [HttpPost("{id}/diagnostics")]
    [Authorize(Roles = "operator")]
    public async Task<IActionResult> RunDiagnostics(string id, DiagnosticsBody body)
    {
        await _mediator.Send(new RunUnitDiagnosticsCommand(id, body.Depth));
        return Accepted();
    }
}
