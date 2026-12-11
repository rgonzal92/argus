namespace Atlas.DeviceService.Controllers;

[ApiController]
[Route("api/unit-checks")]
public class UnitChecksController : ControllerBase
{
    private readonly IMediator _mediator;

    public UnitChecksController(IMediator mediator) => _mediator = mediator;

    [HttpDelete("{id}")]
    public async Task<IActionResult> Delete(string id)
    {
        await _mediator.Send(new CancelUnitCheck.Command(id));
        return NoContent();
    }
}
