namespace Atlas.DeviceService.Controllers;

[ApiController]
[Route("api/config-transfers")]
public class ConfigTransfersController : ControllerBase
{
    private readonly IMediator _mediator;

    public ConfigTransfersController(IMediator mediator) => _mediator = mediator;

    [HttpGet]
    public IActionResult List() => Ok();

    [HttpGet("{id}")]
    public IActionResult Get(string id) => Ok();

    [HttpPost]
    public IActionResult Create(TransferBody body) => Ok();

    [HttpDelete("{id}")]
    [Authorize(Roles = "admin")]
    public async Task<IActionResult> Delete(string id)
    {
        await _mediator.Send(new DeleteConfigTransfer.Command(id));
        return NoContent();
    }
}
