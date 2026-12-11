namespace Atlas.DeviceService.Handlers;

public class CreateUnitCheckHandler : IRequestHandler<CreateUnitCheckCommand, UnitCheckDto>
{
    public Task<UnitCheckDto> Handle(CreateUnitCheckCommand command, CancellationToken ct)
    {
        if (command.Note.Length > 200) throw new ValidationException("a check note is at most 200 characters");
        return Task.FromResult(new UnitCheckDto());
    }
}
